"""futures_sweep.py — 台指期「流動性掃蕩」提醒（只私訊管理者，不發群組，不下單）

什麼是掃蕩：價格刺破一個關鍵高（低）點，把停損單掃掉，然後 5 分K 又收回去。
  掃上方：高點被刺破，5 分K 收在高點下方 → 留意做空
  掃下方：低點被刺破，5 分K 收在低點上方 → 留意做多
關鍵價位（大價位）：上個交易日高低、今日全天高低（含昨夜盤）、今天開盤 30 分鐘高低、本盤（目前這個盤）到目前的高低（要形成 30 分鐘以上）
  一個交易日＝夜盤＋日盤：昨天 15:00 開的夜盤，和今天的日盤是同一天；昨天日盤和前天夜盤是同一天
盤中波段（小價位）：左右各 2 根 5 分K 都比它低（高）的點；只看最近 3 小時、離現價 150 點內，同方向同時只提醒一個
價格先站上（跌破）價位再回來也算（最多停留 3 根 5 分K），停損參考用這段期間最極端的點
提醒裡會標「大價位／小價位」，並附這根 5 分K 的成交量是近 20 根平均的幾倍（只是參考，不拿來過濾）
兩段提醒：
  第 1 段：收回的那根 5 分K 收盤時，提醒「掃蕩出現」
  第 2 段：之後連續 2 根 5 分K 都沒有再創新高（低），而且收盤都在價位的收回那一側 → 提醒「確認」
           中途又創新高（低）或收盤又站回去 → 提醒「失敗」，不用再盯
不提醒：收盤前最後 5 分鐘的訊號、刺破不到 3 點、機器人重啟後不完整的那一根 5 分K
5 分K 是機器人自己每 5 秒抓期交所報價組出來的（用盤中最高最低價補上兩次抓價之間的針）。
數字都在 config.py 的 FUT_SWEEP_ 開頭（沒設定就用預設值）。
"""
import csv
import io
import json
import threading
import os
import re
import time
import unicodedata
import zipfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

import config as cfg
import futures_guard as G

TZ = ZoneInfo("Asia/Taipei")
LEVEL_FILE = "/tmp/futures_levels.json"
ZIP_URL = "https://www.taifex.com.tw/file/taifex/Dailydownload/DailydownloadCSV/Daily_{d}.zip"
HEAD = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Referer": "https://www.taifex.com.tw/cht/3/dlFutPrevious30DaysSalesData"}
NAMES = {"prev_hi": "上個交易日高", "prev_lo": "上個交易日低", "td_hi": "今日全天高", "td_lo": "今日全天低",
         "or_hi": "今日開盤30分高", "or_lo": "今日開盤30分低", "sess_hi": "本盤高", "sess_lo": "本盤低"}
STORED = ("prev_hi", "prev_lo", "td_hi", "td_lo", "or_hi", "or_lo")      # 會存檔的價位（本盤高低隨時在變，不存）
ALIAS = {"day_hi": "prev_hi", "day_lo": "prev_lo", "night_hi": "td_hi", "night_lo": "td_lo"}   # 舊的手動設定名稱（SWEEP_LEVELS）
KEEP_DAYS = 6                                                               # 存檔保留最近幾個交易日的夜盤／日盤紀錄
SESS_NAME = {"0": "日盤", "1": "夜盤"}


def _cfg(name, default):
    return getattr(cfg, name, default)


def cells(s):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def f0(x):
    return f"{x:,.0f}"


def _hm(t):
    """HHMM（5分K 的開始時間）→ "HH:MM"，顯示成這根 K 的結束時間（跟看盤軟體一致，例如 10:40 那根顯示 10:45）；沒有時間回空字串。
    期交所逐筆檔補回來的時間，存的時候已經先無條件捨去到 5 分鐘（見 seed_levels），所以這裡也是同一個換算。"""
    if t is None:
        return ""
    h, m = int(t) // 100, int(t) % 100 + 5
    if m >= 60:
        h, m = (h + 1) % 24, m - 60
    return f"{h:02d}:{m:02d}"


def _b5(t):
    """逐筆時間（HHMMSS）→ 所在 5分K 的開始時間（HHMM），跟機器人自己組的 5分K 對齊"""
    hh, mm = t // 10000, (t // 100) % 100
    return hh * 100 + mm // 5 * 5


def _at(price, t):
    """價位後面加上形成時間，例如 43,433@10:55；沒有時間就只有價位"""
    return f0(price) + (f"@{_hm(t)}" if t is not None else "")


# ───────────── 5 分K 組合 ─────────────
class BarBuilder:
    """把一次一次抓到的報價組成 5 分K。feed() 回傳這次完成的 5 分K 清單（含成交量 v，算不出來是 None）"""

    def __init__(self):
        self.cur = None
        self.skey = None                  # (交易日, 盤別)
        self.hi = None                    # 這個盤到目前的最高、最低（期交所給的）
        self.lo = None
        self.cum = None                   # 這個盤到目前的累計成交量（期交所給的）
        self.prev_at = None               # 上一次抓到報價的時間（算抓價間隔）

    @staticmethod
    def _fin(b):
        c0, c1 = b.pop("cum0", None), b.pop("cum1", None)
        b.pop("skey", None)
        b["v"] = (c1 - c0) if (c0 is not None and c1 is not None and c1 >= c0) else None
        return b

    def feed(self, now, q):
        sess = G.session_of(now)
        if sess is None or q.get("last") is None:
            return []
        p = q["last"]
        # 用期交所給的「成交時間」決定這筆價格屬於哪一根 5 分K（2026-11-17 改）：
        # 以前用「抓到報價的時間」，網路慢或機器人在傳訊息時，前一根最後幾秒的價格會被算進下一根，
        # 波動大時開收盤、高低點就差很多。成交時間比現在早 2 分鐘以上＝還沒有新成交（例如開盤前的舊價），先不用
        ts = q.get("ts")
        if ts is not None and (now - ts) > timedelta(minutes=2):
            return []
        at = ts if (ts is not None and abs((ts - now).total_seconds()) <= 120) else now
        gap = (now - self.prev_at).total_seconds() if self.prev_at is not None else 0.0
        self.prev_at = now
        day = G.trade_day(now)
        hhmm = at.hour * 100 + at.minute // 5 * 5
        if self.cur is not None and self.cur["skey"] == (day, sess) and hhmm < self.cur["t"]:
            hhmm = self.cur["t"]                               # 成交時間偶爾倒退一兩秒：留在目前這根
        key = (day, sess, hhmm)
        skey = (day, sess)
        out = []
        if skey != self.skey:                                  # 換盤：最高最低、累計量重新開始
            if self.cur:
                out.append(self._fin(self.cur))
                self.cur = None
            self.skey, self.hi, self.lo, self.cum = skey, None, None, None
        if self.cur is None or self.cur["key"] != key:
            first = self.cur is None
            if self.cur:
                out.append(self._fin(self.cur))
            partial = first and (at.minute % 5 != 0 or at.second > 20)
            base = self.cum if self.cum is not None else (0 if (first and not partial and hhmm in (845, 1500)) else None)
            self.cur = {"key": key, "skey": skey, "day": day, "sess": sess, "t": hhmm, "o": p, "h": p, "l": p, "c": p,
                        "partial": partial, "cum0": base, "cum1": None, "gap": 0.0}
        b = self.cur
        b["gap"] = max(b.get("gap", 0.0), gap)                 # 這根K棒裡最長的抓價間隔（秒）
        b["h"], b["l"], b["c"] = max(b["h"], p), min(b["l"], p), p
        qh, ql = q.get("high"), q.get("low")
        if qh is not None and self.hi is not None and qh > self.hi:     # 兩次抓價之間創的新高，補進這根的高點
            b["h"] = max(b["h"], qh)
        if ql is not None and self.lo is not None and ql < self.lo:
            b["l"] = min(b["l"], ql)
        for v in (qh, p):
            if v is not None:
                self.hi = v if self.hi is None else max(self.hi, v)
        for v in (ql, p):
            if v is not None:
                self.lo = v if self.lo is None else min(self.lo, v)
        if q.get("vol") is not None:
            b["cum1"] = self.cum = q["vol"]
        return out

    def flush(self):
        """盤結束：回傳 (最後一根, 盤別, 這個盤最高, 最低)；沒東西回 None"""
        if self.skey is None:
            return None
        res = ([self._fin(self.cur)] if self.cur else [], self.skey[1], self.hi, self.lo)
        self.cur, self.skey, self.hi, self.lo, self.cum, self.prev_at = None, None, None, None, None, None
        return res


# ───────────── 掃蕩判斷（純計算）─────────────
GAP_WARN = 15                      # 一根 5 分K 裡抓價間隔超過幾秒，卡片就加註「價位可能有誤差」
LOG_FILE = "/tmp/sweep_log.json"
LOG_NAME = "sweep_log.json"


def us_zone(ts, t=None, sess=None):
    """這個時間點屬於哪個時段：'日盤'、'美股開盤前後'（夜盤，美股 9:30 開盤前 30 分到後 60 分，夏令冬令自動換算）、'夜盤其他'"""
    if ts is None:                                           # 舊紀錄沒存時間：用冬令時間 22:30 當開盤
        if sess == "0":
            return "日盤"
        return "美股開盤前後" if t is not None and 2200 <= t < 2330 else "夜盤其他"
    if G.session_of(ts) == "0":
        return "日盤"
    try:
        ny = ZoneInfo("America/New_York")
        d0 = ts.astimezone(ny).date()
        for k in (-1, 0, 1):
            d = d0 + timedelta(days=k)
            op = datetime(d.year, d.month, d.day, 9, 30, tzinfo=ny).astimezone(TZ)
            if -_cfg("FUT_US_BEFORE", 30) <= (ts - op).total_seconds() / 60 < _cfg("FUT_US_AFTER", 60):
                return "美股開盤前後"
    except Exception:
        pass
    return "夜盤其他"


class Journal:
    """掃蕩紀錄：每次提醒自動記一筆。「確認」那根的收盤價當進場價，之後 FUT_LOG_BARS 根 5分K 內，
    記錄價格在碰到停損之前，先走到停損距離（R）的幾倍。遠停損＝掃蕩極點、近停損＝確認那幾根的最低（高）點，兩種各記一份。
    存在 /tmp 與 GitHub（sweep_log.json），重啟後還在"""

    def __init__(self, load=True):
        self.rows = []
        self.meta = {}                                        # {"weekly": 最近一次週報的日期, "milestone": 已推過的確認單筆數}
        self._lock = threading.Lock()
        if load:
            self.load()

    def load(self):
        data = None
        try:
            data = G.gh_read(LOG_NAME)
        except Exception as e:
            print("掃蕩紀錄讀取失敗：", repr(e)[:100], flush=True)
        if data is None:
            try:
                with open(LOG_FILE, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = []
        self.meta = {}
        if isinstance(data, dict):
            self.meta = data.get("meta") or {}
            data = data.get("rows")
        self.rows = data if isinstance(data, list) else []
        for r in self.rows:                                   # 重啟前還在等確認／追蹤的，記憶體已經沒了：標成中斷
            if r.get("status") in ("wait", "track"):
                was = r.get("status")
                r["status"], r["result"] = "done", ("中斷" if was == "wait" else "完成")

    def _save(self):
        rows = {"rows": self.rows[-2000:], "meta": dict(self.meta)}
        try:
            with open(LOG_FILE, "w", encoding="utf-8") as f:
                json.dump(rows, f, ensure_ascii=False)
        except Exception:
            pass
        if not getattr(G, "GH_TOKEN", ""):
            return

        def go():
            with self._lock:
                try:
                    G.gh_write(LOG_NAME, rows, "更新掃蕩紀錄")
                except Exception as e:
                    print("掃蕩紀錄存檔失敗：", repr(e)[:100], flush=True)
        threading.Thread(target=go, daemon=True).start()

    def opened(self, s, bar, ratio):
        s["jid"] = len(self.rows)
        self.rows.append({"day": bar["day"], "sess": bar["sess"], "t": bar["t"], "ts": datetime.now(TZ).isoformat(timespec="minutes"), "name": Engine._name_line(s),
                          "tier": s["tier"], "dir": s["dir"], "level": s["level"], "ext": s["ext"],
                          "trend": s.get("trend", "未定"), "ratio": round(ratio, 1) if ratio else None,
                          "status": "wait", "result": None})
        self._save()

    def _row(self, s):
        i = s.get("jid")
        return self.rows[i] if i is not None and 0 <= i < len(self.rows) else None

    def failed(self, s):
        r = self._row(s)
        if r:
            r["status"], r["result"] = "done", "失敗"
            self._save()

    def confirmed(self, s, bar):
        r = self._row(s)
        if r:
            near = s.get("near")                               # 近停損：確認那幾根 5分K 的最低點（做空＝最高點）
            r.update(status="track", entry=bar["c"], stop=s["ext"], stop2=near if near is not None else s["ext"],
                     bars=0, rf=0.0, rn=0.0, sf=False, sn=False, result=None)
            self._save()

    def on_bar(self, bar):
        """確認後逐根追蹤：遠停損（掃蕩／影線的極點）與近停損（確認那幾根的最低／最高點）各自記錄「碰到停損之前，
        價格先走到停損距離（R）的幾倍」。同一根 K 棒碰到停損，那根的有利走勢不算（保守）。兩個停損都碰到、或追蹤滿 FUT_LOG_BARS 根就結案"""
        nbars = _cfg("FUT_LOG_BARS", 24)
        changed = False
        for r in self.rows:
            if r.get("status") != "track":
                continue
            changed = True
            if (r["day"], r["sess"]) != (bar["day"], bar["sess"]):
                r["status"], r["result"] = "done", "完成"
                continue
            short = r["dir"] == "short"
            fav = (r["entry"] - bar["l"]) if short else (bar["h"] - r["entry"])
            adv = (bar["h"] - r["entry"]) if short else (r["entry"] - bar["l"])
            r["bars"] += 1
            for stop, rk, sk in ((r["stop"], "rf", "sf"), (r.get("stop2", r["stop"]), "rn", "sn")):
                if r.get(sk):
                    continue
                d = max(abs(stop - r["entry"]), 1)
                if adv >= d:
                    r[sk] = True
                else:
                    r[rk] = max(r.get(rk, 0.0), fav / d)
            if (r.get("sf") and r.get("sn")) or r["bars"] >= nbars:
                r["status"], r["result"] = "done", "完成"
        if changed:
            self._save()

    def digest(self, now):
        """該自動統整給你看的時候，回傳 (標題, 卡片行)；不用就回 None。
        每週六 09:00 之後第一次（有資料才推）；確認單每累積滿 FUT_LOG_MILESTONE 筆（預設 30）再推一次"""
        if not _cfg("FUT_LOG_DIGEST", True) or not self.rows:
            return None
        conf = sum(1 for r in self.rows if r.get("entry") is not None)
        step = _cfg("FUT_LOG_MILESTONE", 30)
        title = None
        if now.weekday() == 5 and now.hour >= 9 and self.meta.get("weekly") != now.date().isoformat():
            self.meta["weekly"] = now.date().isoformat()
            self.meta["milestone"] = conf // step * step
            title = "📊 掃蕩週報"
        elif step and conf // step * step > self.meta.get("milestone", 0):
            self.meta["milestone"] = conf // step * step
            title = f"📊 確認單累積 {conf} 筆"
        if title is None:
            return None
        self._save()
        return title, ["（自動統整）"] + self.lines()[1:]

    # ── 統計報告 ──
    @staticmethod
    def _stat(done, sk, rk, fk):
        """停損放 sk（每筆自己的停損距離＝1R）時，目標 1～4R 各自的成績。
        先走到目標＝贏 +k；先碰停損＝輸 −1；2 小時內都沒到＝0（還沒結算，不算輸）。回傳 [(勝率, 期望R, 平均點數)]"""
        n = len(done)
        out = []
        for k in (1, 2, 3, 4):
            w = ls = 0
            pts = 0.0
            for r in done:
                d = max(abs(r.get(sk, r["stop"]) - r["entry"]), 1)
                if r.get(rk, 0) >= k:
                    w += 1
                    pts += k * d
                elif r.get(fk):
                    ls += 1
                    pts -= d
            out.append((w / n, (k * w - ls) / n, pts / n))
        return out

    @staticmethod
    def _e(x):
        return f"{x:+.1f}" if abs(x) >= 0.995 else f"{x:+.2f}".replace("0.", ".")

    @staticmethod
    def _dot(e):
        return "🟢" if e >= 0.1 else ("🟡" if e > -0.1 else "🔴")

    def lines(self):
        rows = self.rows
        pat = [r for r in rows if r.get("tier") in ("滯漲", "轉折", "破", "箱型", "二攻")]
        rows = [r for r in rows if r.get("tier") not in ("滯漲", "轉折", "破", "箱型", "二攻")]
        if not rows and not pat:
            return ["📊 掃蕩戰績", "還沒有資料", "之後每次掃蕩提醒", "都會自動記錄"]
        conf = [r for r in rows if r.get("entry") is not None]
        fail = [r for r in rows if r.get("result") == "失敗"]
        nb = _cfg("FUT_LOG_BARS", 24)
        min_n = _cfg("FUT_LOG_MIN_N", 10)
        BAR = "─" * 16
        STOPS = (("遠", "stop", "rf", "sf"), ("近", "stop2", "rn", "sn"))

        def done_of(rs):
            return [r for r in rs if r.get("status") == "done" and "rf" in r]

        def best(done, nm_only=None):
            """這組裡期望值最高的 (期望, 停損名, k, 勝率, 點數, 平均停損點數)"""
            cand = []
            for nm, sk, rk, fk in STOPS:
                if nm == "近" and all(r.get("stop2", r["stop"]) == r["stop"] for r in done):
                    continue
                st = self._stat(done, sk, rk, fk)
                ds = sum(max(abs(r.get(sk, r["stop"]) - r["entry"]), 1) for r in done) / len(done)
                for k in range(4):
                    cand.append((st[k][1], nm, k + 1, st[k][0], st[k][2], ds))
            return max(cand, key=lambda c: c[0]) if cand else None

        def row(label, vals):
            return label + "".join(v.rjust(5) for v in vals)

        d_all = done_of(conf)
        L = ["📊 掃蕩戰績", f"提醒 {len(rows)} 次", f"　確認 {len(conf)}　失敗 {len(fail)}", f"　已追蹤完 {len(d_all)} 筆", BAR]
        # ① 結論
        b = best(d_all) if d_all else None
        if b:
            e, nm, k, p, pts, ds = b
            L += ["🏆 目前最佳設定", f"　{nm}停損　目標 {k}R", f"　勝率 {p:.0%}　期望 {self._e(e)}R", f"　約 {pts:+.0f} 點／筆" if abs(pts) >= 1 else "　約 0 點／筆"]
            if e <= 0:
                L += ["⚠️ 沒有賺錢的設定", "　先別照著做"]
            if len(d_all) < 30:
                L += [f"⚠️ 只有 {len(d_all)} 筆", "　先當參考"]
            L.append(BAR)
        # ② 全部：兩種停損各一張表
        if d_all:
            L.append(f"【全部】{len(d_all)} 筆")
            for nm, sk, rk, fk in STOPS:
                if nm == "近" and all(r.get("stop2", r["stop"]) == r["stop"] for r in d_all):
                    continue
                st = self._stat(d_all, sk, rk, fk)
                ds = sum(max(abs(r.get(sk, r["stop"]) - r["entry"]), 1) for r in d_all) / len(d_all)
                L += [f"{nm}停損 平均 {ds:.0f} 點",
                      row("目標", ["1R", "2R", "3R", "4R"]),
                      row("勝率", [f"{x[0]:.0%}" for x in st]),
                      row("期望", [self._e(x[1]) for x in st]),
                      row("點數", [f"{x[2]:+.0f}" for x in st]), ""]
            L.append(BAR)
        # ③ 分組：每組只列最佳的一行（遠、近各一）；樣本太少的合併
        small = []

        def group(title, rs):
            d = done_of(rs)
            if len(d) < min_n:
                if rs:
                    small.append(f"{title} {len(d)} 筆")
                return []
            out = []
            bs = []
            for nm, sk, rk, fk in STOPS:
                if nm == "近" and all(r.get("stop2", r["stop"]) == r["stop"] for r in d):
                    continue
                st = self._stat(d, sk, rk, fk)
                i = max(range(4), key=lambda j: st[j][1])
                bs.append((nm, i + 1, st[i][0], st[i][1]))
            top = max(x[3] for x in bs)
            out.append(f"{self._dot(top)}{title} {len(d)} 筆")
            for nm, k, p, e in bs:
                out.append(f"　{nm} {k}R 勝{p:.0%} {self._e(e)}")
            return out

        def zone(r):
            try:
                ts = datetime.fromisoformat(r["ts"]) if r.get("ts") else None
            except Exception:
                ts = None
            return us_zone(ts, r.get("t"), r.get("sess"))
        sec = [("順逆勢", [(f"{t}", [r for r in conf if r.get("trend") == t]) for t in ("順勢", "逆勢")] +
                [("盤整／未定", [r for r in conf if r.get("trend") not in ("順勢", "逆勢")])]),
               ("時段", [("日盤", [r for r in conf if zone(r) == "日盤"]), ("夜盤 美股開盤前後", [r for r in conf if zone(r) == "美股開盤前後"]),
                       ("夜盤 其他", [r for r in conf if zone(r) == "夜盤其他"])]),
               ("價位", [("大價位", [r for r in conf if r.get("tier") == "大"]), ("小價位", [r for r in conf if r.get("tier") == "小"]),
                       ("影線", [r for r in conf if r.get("tier") == "影線"])])]
        L.append("分組成績（每組最佳目標）")
        for name, gs in sec:
            L += ["", f"▎{name}"]
            for title, rs in gs:
                L += group(title, rs)
        if small:
            L += ["", f"樣本不足 {min_n} 筆（不列）"] + [f"　{x}" for x in small]
        # ④ 型態單：只提醒的訊號
        pl = []
        for tier, title, dr in (("滯漲", "放量滯漲／不跌", None), ("轉折", "結構轉換", None),
                                ("破", "創新低追空", "short"), ("破", "創新高追多", "long"),
                                ("箱型", "箱型上緣（做空）", "short"), ("箱型", "箱型下緣（做多）", "long"),
                                ("二攻", "二次上攻量縮（做空）", "short"), ("二攻", "二次下殺量縮（做多）", "long")):
            rs = [r for r in pat if r.get("tier") == tier and (dr is None or r.get("dir") == dr)]
            if not rs:
                continue
            d = done_of(rs)
            if not d:
                pl += [f"⚪{title}", f"　提醒 {len(rs)} 次　還沒結果"]
                continue
            e, nm, k, p, pts, ds = best(d)
            pl += [f"{self._dot(e)}{title}", f"　提醒 {len(rs)} 次　追蹤 {len(d)} 筆", f"　停損 {ds:.0f} 點", f"　最佳 {k}R 勝{p:.0%} {self._e(e)}"]
        if pl:
            L += ["", BAR, "型態單（只提醒）"] + pl
        L += ["", BAR, "怎麼看",
              "R＝每筆自己的停損距離", "　停損 100 點", "　那一筆的 1R＝100 點",
              f"追蹤 {nb * 5 // 60} 小時，看先到哪裡",
              "勝率＝先到目標的比例", "期望＝每冒 1R 風險", "　平均賺（賠）幾 R",
              "　2 小時沒到目標也沒", "　碰停損的，算 0",
              "點數＝每筆平均賺賠點數",
              "🟢 期望 ≥ +.10", "🟡 −.10 ～ +.10（持平）", "🔴 期望 ≤ −.10",
              "樣本少時別太相信"]
        return L


class Engine:
    def __init__(self, levels=None):
        self.levels = {k: v for k, v in (levels or {}).items() if k in STORED and v}
        self.pivot = (levels or {}).get("pivot") or None   # 基準價＝上個交易日 (高+低+收)/3；收盤在它上面算偏多，下面算偏空
        # 每個交易日一筆：夜盤 n_hi/n_lo、日盤 d_hi/d_lo/d_c（收盤）。夜盤算進「隔天」的交易日（昨夜盤 + 今日日盤 = 今日）
        self.days = {k: dict(v) for k, v in ((levels or {}).get("days") or {}).items() if isinstance(v, dict)}
        self.prev = None                                   # 上個交易日 {"day","hi","lo","c"}
        self.manual = {}                                   # 手動指定的價位（SWEEP_LEVELS），refresh 時不被蓋掉
        self.level_t = {}                                  # 每個價位是哪個時間形成的：{價位名稱: HHMM}，顯示在提醒裡
        if self.days:
            self.refresh(G.trade_day(datetime.now(TZ)))
        self.journal = None                                # 掃蕩紀錄（Journal），沒有就不記
        self.events = []                                   # 新形成的轉折高低點：[("low"／"high", 價位, 時間)]，給持倉的「停損上移」提醒用
        self.last_c = None                                 # (盤別, 最近一根收盤)，日盤結束時算基準價用
        self.pending = []
        self.done = set()
        self.skey = None
        self.sess_open = None
        self.nbars = 0
        self.or_bars = []
        self.hist = []                    # 這個盤已完成的 5 分K
        self.swings = []                  # 盤中波段高低（小價位）
        self.vols = []                    # 這個盤每根 5 分K 的成交量
        self.exc = {}                     # 價位被「收盤站上（跌破）」之後的停留狀態：{價位: {ext 最極端的點, n 停留幾根}}
        self.p2 = []                      # 已經提醒的「二次上攻量縮」：還在盯有沒有碰到停損
        self.shi, self.slo = [], []       # 這個盤所有的轉折高、轉折低（結構轉換用，不會被掃掉就刪）
        self.seed_key = None              # 機器人重啟時，用期交所給的「本盤到目前的高低」補上重啟前的本盤高低
        self.seed_hi = None
        self.seed_lo = None

    def refresh(self, cur_day):
        """由每個交易日的紀錄算出：上個交易日（前夜盤＋日盤）高低收、今日全天（已結束的夜盤段）高低、基準價。
        cur_day＝目前的交易日（YYYY-MM-DD）。日盤收盤後這一天就算完整，變成「上個交易日」"""
        for k in ("prev_hi", "prev_lo", "td_hi", "td_lo"):
            self.levels.pop(k, None)
            self.level_t.pop(k, None)
        self.prev = None
        done = sorted(d for d, g in self.days.items() if g.get("d_hi") is not None and d <= cur_day)
        if done:
            g = self.days[done[-1]]
            hc = [(g[k], g.get(k + "_t")) for k in ("n_hi", "d_hi") if g.get(k) is not None]
            lc = [(g[k], g.get(k + "_t")) for k in ("n_lo", "d_lo") if g.get(k) is not None]
            (hi, hi_t), (lo, lo_t) = max(hc, key=lambda x: x[0]), min(lc, key=lambda x: x[0])
            c = g.get("d_c")
            self.prev = {"day": done[-1], "hi": hi, "lo": lo, "c": c}
            self.levels["prev_hi"], self.levels["prev_lo"] = hi, lo
            self.level_t["prev_hi"], self.level_t["prev_lo"] = hi_t, lo_t
            if c is not None:
                self.pivot = (hi + lo + c) / 3
        g = self.days.get(cur_day)
        if g and g.get("d_hi") is None and g.get("n_hi") is not None and g.get("n_lo") is not None:
            self.levels["td_hi"], self.levels["td_lo"] = g["n_hi"], g["n_lo"]
            self.level_t["td_hi"], self.level_t["td_lo"] = g.get("n_hi_t"), g.get("n_lo_t")
        self.levels.update(self.manual)

    # 盤結束：把這個盤的高低記進它所屬的交易日（夜盤 → 隔天那個交易日，日盤 → 當天）
    def close_session(self, sess, hi, lo, day=None, hi_t=None, lo_t=None):
        if hi is None or lo is None:
            return False
        day = day or (self.skey[0] if self.skey else G.trade_day(datetime.now(TZ)))
        g = self.days.setdefault(day, {})
        if sess == "0":
            g["d_hi"], g["d_lo"], g["d_hi_t"], g["d_lo_t"] = hi, lo, hi_t, lo_t
            if self.last_c and self.last_c[0] == "0":
                g["d_c"] = self.last_c[1]
            self.levels.pop("or_hi", None)
            self.levels.pop("or_lo", None)
        else:
            g["n_hi"], g["n_lo"], g["n_hi_t"], g["n_lo_t"] = hi, lo, hi_t, lo_t
        for k in sorted(self.days)[:-KEEP_DAYS]:
            del self.days[k]
        self.refresh(day)
        self.pending, self.swings = [], []
        return True

    def seed_session(self, day, sess, hi, lo):
        """重啟後記憶體是空的：把期交所給的「本盤到目前的最高、最低」當成早就形成的本盤高低（重啟前創的，一定超過 30 分鐘）"""
        self.seed_key, self.seed_hi, self.seed_lo = (day, sess), hi, lo

    def retire_passed(self, day, sess, hi, lo):
        """機器人剛啟動（或重啟）時：這個盤已經超過（跌破）的價位，不知道當時有沒有提醒過，一律當成用掉了，避免重複提醒"""
        mn = _cfg("FUT_SWEEP_MIN", 3)
        gone = []
        for name, level in self.levels.items():
            up = name.endswith("_hi")
            if (up and hi is not None and hi >= level + mn) or ((not up) and lo is not None and lo <= level - mn):
                self.done.add((day, sess, name))
                gone.append(name)
        return gone

    @staticmethod
    def _tier_line(s):
        if s["tier"] in ("滯漲", "轉折", "破", "箱型", "二攻"):
            return {"滯漲": "級別 放量滯漲", "轉折": "級別 結構轉換", "破": "級別 破全日高低", "箱型": "級別 箱型第二次出量", "二攻": "級別 二次上攻量縮"}[s["tier"]]
        return "級別 影線" if s["tier"] == "影線" else f"級別 {s['tier']}價位"

    @staticmethod
    def _name_lines(s):
        """卡片用的「哪一個價位」：有形成時間時，一行放得下就 名稱 價位@時間，放不下就拆兩行"""
        t = s.get("lt")
        if t is None or s["tier"] not in ("大", "小", "破"):
            return [Engine._name_line(s)]
        head = (NAMES[s["name"]] if s["tier"] == "大" else
                ("盤中波段高" if s["dir"] == "short" else "盤中波段低") if s["tier"] == "小" else
                ("創新低追空" if s["dir"] == "short" else "創新高追多"))
        one = f"{head} {_at(s['level'], t)}"
        if cells(one) <= 24:
            return [one]
        return [f"{head} {f0(s['level'])}", f"形成 {_hm(t)}"]

    @staticmethod
    def _name_line(s):
        lv = _at(s["level"], s.get("lt"))
        if s["tier"] == "滯漲":
            return f"{'高檔放量滯漲' if s['dir'] == 'short' else '低檔放量不跌'} {_at(s['level'], s.get('t'))}"
        if s["tier"] == "轉折":
            return f"{'高點降低' if s['dir'] == 'short' else '低點墊高'} {f0(s['level'])}"
        if s["tier"] == "破":
            return f"{'創新低追空' if s['dir'] == 'short' else '創新高追多'} {lv}"
        if s["tier"] == "箱型":
            return f"箱型{'上' if s['dir'] == 'short' else '下'}緣 {f0(s['level'])}"
        if s["tier"] == "二攻":
            return f"二次{'上攻' if s['dir'] == 'short' else '下殺'}量縮 {_at(s['level'], s.get('lt'))}"
        if s["tier"] == "影線":
            return f"{'長上影線高點' if s['dir'] == 'short' else '長下影線低點'} {_at(s['level'], s.get('lt'))}"
        return f"{NAMES[s['name']]} {lv}" if s["tier"] == "大" else f"盤中波段{'高' if s['dir'] == 'short' else '低'} {lv}"

    def _trend_tag(self, s, up, bar):
        """今日偏多／偏空與順勢逆勢的標籤（同時記到 s["trend"] 給紀錄用）"""
        if self.pivot:                                        # 收盤在前一個日盤的基準價上面＝偏多，下面＝偏空
            trend = bar["c"] - self.pivot
            with_trend = (trend < 0) if up else (trend > 0)
            s["trend"] = "順勢" if with_trend else "逆勢"
            return f"{'偏多' if trend > 0 else '偏空'}（{'順勢' if with_trend else '逆勢'}）"
        trend = bar["c"] - self.sess_open if self.sess_open else 0
        if self.nbars <= 1:
            s["trend"] = "未定"
            return "剛開盤 走勢未定"
        if abs(trend) < 30:
            s["trend"] = "盤整"
            return "今日走勢 盤整"
        with_trend = (trend < 0) if up else (trend > 0)
        s["trend"] = "順勢" if with_trend else "逆勢"
        return f"今日{'偏多' if trend > 0 else '偏空'}（{'順勢' if with_trend else '逆勢'}）"

    def _wick_text(self, s, bar, ratio=None):
        up = s["dir"] == "short"
        L = ["🔻 長上影線，留意做空" if up else "🔺 長下影線，留意做多", "級別 影線", f"影線 {s['pierce']:.0f} 點",
             f"{'高' if up else '低'}點 {_at(s['level'], s.get('lt'))}", f"收盤 {_at(bar['c'], bar['t'])}"]
        if ratio is not None:
            L.append(f"這根成交量 {ratio:.1f} 倍均量")
        L += [self._trend_tag(s, up, bar), f"停損參考 {_at(s['ext'], s.get('ext_t'))} {'上' if up else '下'}", f"接著看 {_cfg('FUT_SWEEP_BARS', 2)} 根 5分K"]
        if self.journal:
            self.journal.opened(s, bar, ratio)
        return L

    def _sweep_text(self, s, bar, ratio=None):
        up = s["dir"] == "short"
        tag = self._trend_tag(s, up, bar)
        sign = "高" if up else "低"
        L = ["🔻 掃上方，留意做空" if up else "🔺 掃下方，留意做多", self._tier_line(s), *self._name_lines(s)]
        if s["tier"] == "小":
            L.append(f"{s['t'] // 100:02d}:{s['t'] % 100:02d} 形成")
        L += [f"刺破 {s['pierce']:.0f} 點", f"{sign}點 {_at(s['ext'], s.get('ext_t'))}"]
        if s.get("held"):
            L.append(f"先在價位{'上' if up else '下'}方 {s['held']} 根")
        L.append(f"5分K 收回 {_at(bar['c'], bar['t'])}")
        if ratio is not None:
            L.append(f"這根成交量 {ratio:.1f} 倍均量")
        L += [tag, f"停損參考 {_at(s['ext'], s.get('ext_t'))} {'上' if up else '下'}", f"接著看 {_cfg('FUT_SWEEP_BARS', 2)} 根 5分K"]
        if self.journal:
            self.journal.opened(s, bar, ratio)
        return L

    def _update_swings(self):
        """每多一根 5 分K：往回看第 N 根，如果它比左右各 N 根都高（低），就成為一個波段高（低）"""
        n = _cfg("FUT_SWEEP_SWING_N", 2)
        h = self.hist
        i = len(h) - 1 - n
        if i < n:
            return
        b, left, right = h[i], h[i - n:i], h[i + 1:i + 1 + n]
        if b["h"] > max(x["h"] for x in left) and b["h"] >= max(x["h"] for x in right):
            self.swings.append({"dir": "short", "level": b["h"], "idx": i, "t": b["t"], "name": f"sw_hi_{b['t']}"})
            self.events.append(("high", b["h"], b["t"]))
        if b["l"] < min(x["l"] for x in left) and b["l"] <= min(x["l"] for x in right):
            self.swings.append({"dir": "long", "level": b["l"], "idx": i, "t": b["t"], "name": f"sw_lo_{b['t']}"})
            self.events.append(("low", b["l"], b["t"]))
        # 結構轉換用的「大轉折」：左右各 FUT_STRUCT_N 根（預設 4 根＝20 分鐘）都比它低（高），而且從它到兩側最低（高）點至少 FUT_STRUCT_SWING 點，小波動不算
        n2, sz = _cfg("FUT_STRUCT_N", 4), _cfg("FUT_STRUCT_SWING", 60)
        i2 = len(h) - 1 - n2
        if i2 >= n2:
            b, win = h[i2], h[i2 - n2:i2 + n2 + 1]
            left, right = h[i2 - n2:i2], h[i2 + 1:i2 + 1 + n2]
            if b["h"] > max(x["h"] for x in left) and b["h"] >= max(x["h"] for x in right) and b["h"] - min(x["l"] for x in win) >= sz:
                self.shi.append({"idx": i2, "level": b["h"], "t": b["t"]})
            if b["l"] < min(x["l"] for x in left) and b["l"] <= min(x["l"] for x in right) and max(x["h"] for x in win) - b["l"] >= sz:
                self.slo.append({"idx": i2, "level": b["l"], "t": b["t"]})

    def on_bar(self, bar):
        """一根完成的 5 分K → 回傳要提醒的文字清單（每則是 list of 行）"""
        out = []
        if bar.get("partial"):
            return out
        skey = (bar["day"], bar["sess"])
        self.last_c = (bar["sess"], bar["c"])
        if self.journal:
            self.journal.on_bar(bar)
        if skey != self.skey:
            self.skey, self.sess_open, self.pending, self.or_bars, self.nbars = skey, None, [], [], 0
            self.watch_live, self.trail = [], []
            self.hist, self.swings, self.vols, self.exc = [], [], [], {}
            self.shi, self.slo, self.p2 = [], [], []
            if self.seed_key != skey:
                self.seed_hi = self.seed_lo = None
            if bar["sess"] == "0":
                self.levels.pop("or_hi", None)
                self.levels.pop("or_lo", None)
                self.level_t.pop("or_hi", None)
                self.level_t.pop("or_lo", None)
        if self.sess_open is None:
            self.sess_open = bar["o"]
        self.nbars += 1
        need = _cfg("FUT_SWEEP_BARS", 2)
        mn = _cfg("FUT_SWEEP_MIN", 3)
        # 這根的成交量是平常的幾倍（掃蕩與長影線要不小於 FUT_SWEEP_VOLMIN 倍才提醒）
        prior = [v for v in self.vols[-20:] if v]
        ratio = (bar["v"] / (sum(prior) / len(prior))) if (bar.get("v") and len(prior) >= 6) else None
        weak = ratio is not None and ratio < _cfg("FUT_SWEEP_VOLMIN", 1.0)        # 這根量比平常還小：掃蕩／長影線都不提醒
        # 開盤 30 分鐘高低（日盤 08:45～09:15）
        if bar["sess"] == "0":
            if bar["t"] < 915:
                self.or_bars.append(bar)
            elif "or_hi" not in self.levels and len(self.or_bars) >= 6:
                ob_h, ob_l = max(self.or_bars, key=lambda b: b["h"]), min(self.or_bars, key=lambda b: b["l"])
                self.levels["or_hi"], self.levels["or_lo"] = ob_h["h"], ob_l["l"]
                self.level_t["or_hi"], self.level_t["or_lo"] = ob_h["t"], ob_l["t"]
        # 1. 先處理已經在等確認的掃蕩
        keep = []
        for s in self.pending:
            up = s["dir"] == "short"
            s["n"] += 1
            s["near"] = max(s.get("near", bar["h"]), bar["h"]) if up else min(s.get("near", bar["l"]), bar["l"])
            broke = (bar["h"] > s["ext"]) if up else (bar["l"] < s["ext"])
            back = (bar["c"] >= s["level"]) if up else (bar["c"] <= s["level"])
            who = f"（{'做空' if up else '做多'}）"
            if broke or back:
                why = ("又創高 " if up else "又創低 ") + _at(bar["h"] if up else bar["l"], bar["t"]) if broke else \
                      ("收盤又站上 " if up else "收盤又跌破 ") + f0(s["level"])
                out.append([f"❌ 掃蕩失敗{who}", self._tier_line(s), *self._name_lines(s), why, "這個訊號不用看了"])
                if self.journal:
                    self.journal.failed(s)
            elif s["n"] >= need:
                out.append([f"✅ 掃蕩確認{who}", self._tier_line(s), *self._name_lines(s),
                            f"連 {need} 根 沒再創{'高' if up else '低'}", f"現價 {f0(bar['c'])}",
                            f"停損參考 {_at(s['ext'], s.get('ext_t'))} {'上' if up else '下'}"])
                if self.journal:
                    self.journal.confirmed(s, bar)
                self.trail.append({"dir": s["dir"], "ext": s["ext"], "et": s.get("ext_t"), "n": 0})     # 確認後還會再盯一陣子，有更高的點就跟著移
            else:
                keep.append(s)
        self.pending = keep
        # 1b. 已經提醒過的「留意」：又創新高（低）就作廢，不能再說高點降低
        keep_w = []
        for w in self.watch_live:
            w["age"] += 1
            hit = (bar["h"] > w["a"]) if w["up"] else (bar["l"] < w["a"])
            if hit:
                out.append(["👀 留意作廢", f"又{'創高' if w['up'] else '創低'} {f0(bar['h'] if w['up'] else bar['l'])}",
                            f"{'高點' if w['up'] else '低點'} {_at(w['a'], w.get('at'))}", "已被突破", "這個形態不成立"])
            elif w["age"] < 12:
                keep_w.append(w)
        self.watch_live = keep_w
        # 1c. 掃蕩確認後又出現更高（低）的點：停損參考跟著移，提醒一次
        keep_t = []
        for t in self.trail:
            t["n"] += 1
            up_t = t["dir"] == "short"
            hit = (bar["h"] > t["ext"]) if up_t else (bar["l"] < t["ext"])
            if hit:
                newe = bar["h"] if up_t else bar["l"]
                out.append([f"⚠️ 掃蕩確認後又{'創高' if up_t else '創低'}（{'做空' if up_t else '做多'}）",
                            f"新{'高' if up_t else '低'} {_at(newe, bar['t'])}", f"停損參考 改放 {f0(newe)} {'上' if up_t else '下'}",
                            f"原來 {_at(t['ext'], t.get('et'))}"])
                t["ext"], t["et"] = newe, bar["t"]
            if t["n"] < 6:
                keep_t.append(t)
        self.trail = keep_t
        # 2. 盤中波段高低：先更新，再看這根有沒有把它們掃掉
        self.hist.append(bar)
        self._update_swings()
        # 收盤前最後 5 分鐘不提醒（但價位還是照常更新）
        last_bar = (bar["sess"] == "0" and bar["t"] >= 1340) or (bar["sess"] == "1" and 455 <= bar["t"] < 500)
        fired = set()
        if not last_bar:
            busy = {s["name"] for s in self.pending}
            lv = dict(self.levels)
            prev = self.hist[:-1]                       # 本盤高低（到上一根為止）：形成至少 30 分鐘才算，不然剛創高就被自己掃，沒意義
            if prev:
                hi_i = max(range(len(prev)), key=lambda i: (prev[i]["h"], -i))
                lo_i = min(range(len(prev)), key=lambda i: (prev[i]["l"], i))
                cur_i = len(self.hist) - 1
                if cur_i - hi_i >= _cfg("FUT_SWEEP_SESS_AGE", 6):
                    lv["sess_hi"] = prev[hi_i]["h"]
                    self.level_t["sess_hi"] = prev[hi_i]["t"]
                if cur_i - lo_i >= _cfg("FUT_SWEEP_SESS_AGE", 6):
                    lv["sess_lo"] = prev[lo_i]["l"]
                    self.level_t["sess_lo"] = prev[lo_i]["t"]
            if self.seed_key == skey:
                if self.seed_hi is not None:
                    if self.seed_hi >= lv.get("sess_hi", -1):
                        self.level_t["sess_hi"] = None           # 重啟前的高點：時間不知道
                    lv["sess_hi"] = max(lv.get("sess_hi", self.seed_hi), self.seed_hi)
                if self.seed_lo is not None:
                    if self.seed_lo <= lv.get("sess_lo", 1e9):
                        self.level_t["sess_lo"] = None
                    lv["sess_lo"] = min(lv.get("sess_lo", self.seed_lo), self.seed_lo)
            for name, level in lv.items():
                dk = (bar["day"], bar["sess"], name if not name.startswith("sess_") else f"{name}@{level}")
                if name in busy or dk in self.done:
                    continue
                up = name.endswith("_hi")
                xk = f"{name}@{level}"
                ex = self.exc.get(xk)
                hold = _cfg("FUT_SWEEP_HOLD", 3)
                beyond = (bar["c"] >= level) if up else (bar["c"] <= level)         # 這根收在價位的「外側」（站上高點／跌破低點）
                reach = (bar["h"] >= level + mn) if up else (bar["l"] <= level - mn)
                if beyond:                                                          # 還沒收回：記下停留幾根、最極端的點（停損要放這個點外面）
                    if ex is None and reach:
                        ex = self.exc[xk] = {"ext": level, "n": 0}
                    if ex is not None and not ex.get("dead"):
                        if (bar["h"] >= ex["ext"]) if up else (bar["l"] <= ex["ext"]):
                            ex["et"] = bar["t"]                                     # 極端點是哪一根形成的
                        ex["ext"] = max(ex["ext"], bar["h"]) if up else min(ex["ext"], bar["l"])
                        ex["n"] += 1
                        if ex["n"] > hold:                                          # 站太久了：不算掃蕩，等它回來也不提醒
                            ex["dead"] = True
                    continue
                self.exc.pop(xk, None)                                              # 這根收回來了
                if ex is not None and ex.get("dead"):
                    self.done.add(dk)                                               # 已經站上（跌破）很久才回來：這個價位在這個盤已經被用掉了，不再提醒
                    continue
                far = max(bar["h"], ex["ext"]) if (up and ex) else bar["h"] if up else (min(bar["l"], ex["ext"]) if ex else bar["l"])
                if (up and far < level + mn) or ((not up) and far > level - mn):
                    continue
                if weak:
                    continue                                                        # 量太小的掃蕩不提醒（價位沒用掉，之後帶量再掃還會報）
                far_t = (ex.get("et") if (ex and ((ex["ext"] > bar["h"]) if up else (ex["ext"] < bar["l"]))) else bar["t"])
                s = {"dir": "short" if up else "long", "name": name, "level": level, "ext": far, "ext_t": far_t,
                     "pierce": (far - level) if up else (level - far), "n": 0, "tier": "大", "held": ex["n"] if ex else 0,
                     "lt": self.level_t.get(name)}
                self.done.add(dk)
                self.pending.append(s)
                fired.add(s["dir"])
                out.append(self._sweep_text(s, bar, ratio))
        if _cfg("FUT_SMALL_ON", False):                    # 小價位（盤中 5 分波段高低）掃蕩：太多、沒有量能把關，預設關；有量能把關的版本是「二次上攻量縮」
            idx, age, dist = len(self.hist) - 1, _cfg("FUT_SWEEP_SWING_AGE", 36), _cfg("FUT_SWEEP_SWING_DIST", 150)
            alive, cands = [], {"short": [], "long": []}
            for w in self.swings:
                if idx - w["idx"] > age:
                    continue                                              # 太久以前的不算
                up = w["dir"] == "short"
                if (bar["h"] > w["level"]) if up else (bar["l"] < w["level"]):      # 被刺破了：不管有沒有收回，這個價位用掉了
                    ok = (bar["h"] >= w["level"] + mn and bar["c"] < w["level"]) if up else (bar["l"] <= w["level"] - mn and bar["c"] > w["level"])
                    if ok and abs(bar["c"] - w["level"]) <= dist:
                        cands[w["dir"]].append(w)
                    continue
                alive.append(w)
            self.swings = alive
            if not last_bar:
                for d, ws in cands.items():
                    if weak or not ws or d in fired or any(p["tier"] == "小" and p["dir"] == d for p in self.pending):
                        continue
                    w = max(ws, key=lambda x: x["level"]) if d == "short" else min(ws, key=lambda x: x["level"])
                    up = d == "short"
                    s = {"dir": d, "name": w["name"], "level": w["level"], "t": w["t"], "lt": w["t"], "n": 0, "tier": "小",
                         "ext": bar["h"] if up else bar["l"], "ext_t": bar["t"], "pierce": (bar["h"] - w["level"]) if up else (w["level"] - bar["l"])}
                    self.pending.append(s)
                    out.append(self._sweep_text(s, bar, ratio))
        if _cfg("FUT_WICK_ON", True) and not last_bar:                                # 長影線：不需要任何價位，只看這根 K 棒本身
            rng = bar["h"] - bar["l"]
            prior = self.hist[-21:-1]
            avg = (sum(b["h"] - b["l"] for b in prior) / len(prior)) if len(prior) >= 6 else 0
            need_pts = max(_cfg("FUT_WICK_MIN", 60), _cfg("FUT_WICK_MULT", 2.5) * avg)      # 至少 60 點，而且要是平常一根 K 棒的 2.5 倍以上
            fresh = {p["dir"] for p in self.pending if p["n"] == 0}                        # 這根已經因為掃蕩提醒過的方向，不重複
            for d, wick in (("long", min(bar["o"], bar["c"]) - bar["l"]), ("short", bar["h"] - max(bar["o"], bar["c"]))):
                if rng <= 0 or wick < need_pts or wick < _cfg("FUT_WICK_PCT", 0.6) * rng:
                    continue
                if weak or d in fresh or any(p["tier"] == "影線" and p["dir"] == d for p in self.pending):
                    continue
                lvl = bar["l"] if d == "long" else bar["h"]
                w = {"dir": d, "name": f"wick_{bar['t']}", "level": lvl, "ext": lvl, "pierce": wick, "n": 0, "tier": "影線", "t": bar["t"], "lt": bar["t"], "ext_t": bar["t"]}
                self.pending.append(w)
                out.append(self._wick_text(w, bar, ratio))
        if _cfg("FUT_PAT_ON", True) and not last_bar:
            out += self._patterns(bar, skey, ratio)
        if _cfg("FUT_2P_ON", True):
            out += self._second_push(bar, skey, last_bar)
        if bar.get("v"):
            self.vols.append(bar["v"])
        return out

    def _pat_card(self, s, bar, lines):
        """型態提醒：貼上走勢標籤與停損，並直接記進掃蕩紀錄（進場價＝這根收盤，停損＝停損參考）"""
        up = s["dir"] == "short"
        tag = self._trend_tag(s, up, bar)
        L = lines + [tag, f"停損參考 {_at(s['ext'], s.get('ext_t'))} {'上' if up else '下'}"]
        if self.journal:
            self.journal.opened(s, bar, None)
            self.journal.confirmed(s, bar)
        return L

    def _patterns(self, bar, skey, ratio):
        """高檔放量滯漲／低檔放量不跌、結構轉換（高點降低＋收盤跌破頸線／低點墊高＋收盤站上頸線）。都只是提醒，不下單"""
        out = []
        hi, lo = max(b["h"] for b in self.hist), min(b["l"] for b in self.hist)
        if self.seed_key == skey:                                   # 重啟後補上重啟前的本盤高低
            if self.seed_hi is not None:
                hi = max(hi, self.seed_hi)
            if self.seed_lo is not None:
                lo = min(lo, self.seed_lo)
        cool = _cfg("FUT_PAT_COOL", 6)
        last = self.__dict__.setdefault("_pat_last", {})
        ready = lambda key: self.nbars - last.get(key, -999) >= cool
        rng = bar["h"] - bar["l"]
        # ① 放量滯漲／不跌：量大，但實體小、收在區間的一側，而且在本盤高（低）附近
        if _cfg("FUT_STALL_ON", True) and rng > 0 and ratio is not None and ratio >= _cfg("FUT_STALL_VOL", 2.0) \
                and abs(bar["c"] - bar["o"]) <= _cfg("FUT_STALL_BODY", 0.4) * rng:
            near, mid = _cfg("FUT_STALL_NEAR", 40), bar["l"] + rng / 2
            for d in ("short", "long"):
                up = d == "short"
                if not ((bar["c"] <= mid and bar["h"] >= hi - near) if up else (bar["c"] >= mid and bar["l"] <= lo + near)):
                    continue
                if not ready(("stall", d)):
                    continue
                last[("stall", d)] = self.nbars
                lv = bar["h"] if up else bar["l"]
                s = {"dir": d, "name": f"stall_{bar['t']}", "level": lv, "ext": lv, "pierce": 0, "n": 0, "tier": "滯漲", "t": bar["t"]}
                out.append(self._pat_card(s, bar, ["🔻 高檔放量滯漲" if up else "🔺 低檔放量不跌", "留意轉空（觀察）" if up else "留意轉多（觀察）",
                                                   f"這根量 {ratio:.1f} 倍均量", f"{'高' if up else '低'}點 {_at(lv, bar['t'])}",
                                                   f"收盤 {_at(bar['c'], bar['t'])}", f"收在{'下' if up else '上'}半"]))
        # ② 結構轉換：最近兩個轉折高（低）一個比一個低（高），收盤跌破（站上）它們之間的頸線
        if _cfg("FUT_STRUCT_ON", True):
            tol, near, age = _cfg("FUT_STRUCT_TOL", 30), _cfg("FUT_STRUCT_NEAR", 80), _cfg("FUT_STRUCT_AGE", 24)
            done = self.__dict__.setdefault("_struct_done", set())
            cur = len(self.hist) - 1
            for d, pts_ in (("short", self.shi), ("long", self.slo)):
                if len(pts_) < 2:
                    continue
                up = d == "short"
                a, b = pts_[-2], pts_[-1]
                key = (skey, d, a["idx"], b["idx"])
                if key in done or cur <= b["idx"] or cur - b["idx"] > age:
                    continue
                if up and not (b["level"] <= a["level"] + tol and a["level"] >= hi - near):         # 第二個高可以比前高多一點（故意掃一下高點），多超過 tol 點就是真突破
                    continue
                if (not up) and not (b["level"] >= a["level"] - tol and a["level"] <= lo + near):
                    continue
                seg = self.hist[a["idx"]:b["idx"] + 1]
                neck = min(x["l"] for x in seg) if up else max(x["h"] for x in seg)
                if not ((bar["c"] < neck) if up else (bar["c"] > neck)):
                    # 還沒跌破（站上）頸線：高點降低已經成立，先提醒「留意」，不用等頸線
                    wkey = ("watch",) + key
                    if _cfg("FUT_WATCH_LH", False) and wkey not in done and ready(("watch", d)):
                        done.add(wkey)
                        last[("watch", d)] = self.nbars
                        self.watch_live.append({"up": up, "a": a["level"], "at": a["t"], "age": 0})
                        out.append(["👀 高點降低（留意轉空）" if up else "👀 低點墊高（留意轉多）", "級別 結構轉換（未確認）",
                                    f"{'高點降低' if up else '低點墊高'} {_at(a['level'], a['t'])}",
                                    f"→ {_at(b['level'], b['t'])}",
                                    f"頸線 {f0(neck)}",
                                    f"收盤{'跌破' if up else '站上'}才確認",
                                    f"{'站回' if up else '跌破'} {_at(a['level'], a['t'])}",
                                    f"{'上' if up else '下'}就失效",
                                    f"現價 {f0(bar['c'])}"])
                    continue
                done.add(key)
                if not ready(("struct", d)):
                    continue
                swept = (b["level"] - a["level"]) if up else (a["level"] - b["level"])      # >0＝第二個轉折比前面多掃了幾點
                last[("struct", d)] = self.nbars
                s = {"dir": d, "name": f"struct_{bar['t']}", "level": b["level"], "ext": b["level"], "pierce": 0, "n": 0, "tier": "轉折", "t": bar["t"]}
                head = (f"{'高點降低' if up else '低點墊高'} {_at(a['level'], a['t'])}" if swept <= 0 else f"{'掃高' if up else '掃低'} {_at(a['level'], a['t'])}")
                extra = [] if swept <= 0 else [f"只{'高' if up else '低'} {swept:.0f} 點 沒續{'漲' if up else '跌'}"]
                out.append(self._pat_card(s, bar, ["🔻 結構轉換（轉空）" if up else "🔺 結構轉換（轉多）", "級別 結構轉換",
                                                   head, f"→ {_at(b['level'], b['t'])}", *extra,
                                                   f"收盤{'跌破' if up else '站上'} {f0(neck)}", f"收盤 {_at(bar['c'], bar['t'])}"] ) + ["建議 1 口小試"])
        # ②b 跨過多空分界（昨天高低收平均）：收盤站到分界另一側 FUT_PIVOT_BUF 點以上，才算大方向換邊。比結構轉換慢，但是比較可靠
        if _cfg("FUT_PIVOT_ON", True) and self.pivot:
            buf = _cfg("FUT_PIVOT_BUF", 20)
            if getattr(self, "_pv_ref", None) != self.pivot:         # 換了新的一天（分界變了）：重新記是在哪一側，不提醒
                self._pv_ref, self._pv_side = self.pivot, None
            new = 1 if bar["c"] > self.pivot + buf else (-1 if bar["c"] < self.pivot - buf else None)
            if new is not None:
                side, self._pv_side = self._pv_side, new
                if side is not None and new != side and ready(("pivot", "x")):
                    last[("pivot", "x")] = self.nbars
                    dn = new < 0
                    out.append([f"🔻 跨到分界下方（偏空）" if dn else "🔺 跨到分界上方（偏多）", "級別 大方向",
                                f"分界 {f0(self.pivot)}", "（昨天高低收平均）",
                                f"收盤 {_at(bar['c'], bar['t'])}", f"從偏{'多' if dn else '空'}變偏{'空' if dn else '多'}",
                                "結構可能轉換", "比結構轉換慢一點", "但比較可靠",
                                f"{'站回' if dn else '跌回'} {f0(self.pivot)}", f"{'上' if dn else '下'}就失效"])
        # ④ 箱型上（下）緣第二次出量掃蕩：衝刺之後的盤整區間，上緣被放量刺破又收回（第二次）→ 留意做空；下緣反之
        if _cfg("FUT_BOX_ON", True):
            out += self._box_sweep(bar, skey, ready, last)
        # ③ 創新低追空／創新高追多：收盤跌破（站上）「全日（含夜盤）」的低（高）點。只記進掃蕩紀錄，不推播
        if _cfg("FUT_BREAK_ON", True) and self.journal:
            self._break_log(bar, skey, ready, last)
        return out

    def _second_push(self, bar, skey, last_bar):
        """二次上攻量縮（做空；下殺量縮＝做多的鏡像）：
        ① 前面有一個高點，形成時帶量（衝高出量一次，前後 3 根的平均量 ≥ 平常 FUT_2P_VOLX 倍），之後回落至少 FUT_2P_PULL 點；
        ② 這次第二次上攻，高點進到「前高下 FUT_2P_NEAR 點」到「前高上 FUT_2P_BREAK 點」之間（還沒真的突破）；
        ③ 這一段上攻的平均量不大於前面那次（× FUT_2P_RATIO）＝沒有追價力道。
        提醒的時機是『快衝回前高』（預設前高下 50 點內就看得到），停損參考＝前高上 FUT_2P_STOP 點。每個前高只提醒一次"""
        out = []
        h = self.hist
        stop_pts = _cfg("FUT_2P_STOP", 25)
        keep = []
        for w in self.p2:                                       # 已提醒的：碰到停損參考就說一聲
            w["age"] += 1
            up = w["dir"] == "short"
            if (bar["h"] > w["stop"]) if up else (bar["l"] < w["stop"]):
                out.append([f"❌ 二次{'上攻' if up else '下殺'}失敗（{'做空' if up else '做多'}）", f"又{'創高' if up else '創低'} {_at(bar['h'] if up else bar['l'], bar['t'])}",
                            f"碰到停損參考 {f0(w['stop'])}", "這個訊號不用看了"])
            elif w["age"] < 12:
                keep.append(w)
        self.p2 = keep
        n, vx, pull = _cfg("FUT_2P_N", 3), _cfg("FUT_2P_VOLX", 1.5), _cfg("FUT_2P_PULL", 60)
        near, brk, ratio_max = _cfg("FUT_2P_NEAR", 50), _cfg("FUT_2P_BREAK", 30), _cfg("FUT_2P_RATIO", 1.0)
        cur, age = len(h) - 1, _cfg("FUT_2P_AGE", 48)
        if last_bar or cur < n + 8:
            return out
        for d in ("short", "long"):
            up = d == "short"
            best = None
            for i in range(max(2, cur - age), cur - n - 1):
                b = h[i]
                px = b["h"] if up else b["l"]
                left, right = h[max(0, i - n):i], h[i + 1:i + 1 + n]
                if not left or len(right) < n:
                    continue
                if up and not (px > max(x["h"] for x in left) and px >= max(x["h"] for x in right)):
                    continue
                if (not up) and not (px < min(x["l"] for x in left) and px <= min(x["l"] for x in right)):
                    continue
                key = (bar["day"], bar["sess"], "2p", d, b["t"])
                if key in self.done:
                    continue
                after = h[i + 1:cur]                                   # 前高之後、到上一根為止
                if not after:
                    continue
                if (max(x["h"] for x in after) > px + brk) if up else (min(x["l"] for x in after) < px - brk):
                    self.done.add(key)                                 # 已經真的突破（過前高超過 brk 點）：這個前高不用了
                    continue
                win = h[max(0, i - 2):i + 1]                           # 前高形成那一段（含前 2 根）的量
                base = [x["v"] for x in h[max(0, i - 22):max(0, i - 2)] if x.get("v")]
                if len(base) < 6 or not all(x.get("v") for x in win):
                    continue
                v1 = sum(x["v"] for x in win) / len(win)
                if v1 < vx * (sum(base) / len(base)):
                    continue                                          # 前高那次沒有出量
                lo_i = min(range(i + 1, cur), key=lambda k: (h[k]["l"], k)) if up else max(range(i + 1, cur), key=lambda k: (h[k]["h"], -k))
                depth = (px - h[lo_i]["l"]) if up else (h[lo_i]["h"] - px)
                if depth < pull:
                    continue                                          # 沒有明顯回落
                leg = h[lo_i + 1:cur + 1]                              # 回落低點之後的這一段上攻（含這根）
                if len(leg) < _cfg("FUT_2P_LEG", 2) or not all(x.get("v") for x in leg):
                    continue
                v2 = sum(x["v"] for x in leg) / len(leg)
                if v2 > ratio_max * v1:
                    continue                                          # 這次的量比前面大：不是量縮
                reach = (bar["h"] >= px - near) if up else (bar["l"] <= px + near)
                if not reach:
                    continue
                if (bar["h"] > px + brk) if up else (bar["l"] < px - brk):
                    self.done.add(key)
                    continue
                cand = (px, i, key, v1, v2, base, depth)
                if best is None or (up and px > best[0]) or ((not up) and px < best[0]):
                    best = cand
            if best is None:
                continue
            px, i, key, v1, v2, base, depth = best
            self.done.add(key)
            stop = px + stop_pts if up else px - stop_pts
            gap = (px - bar["c"]) if up else (bar["c"] - px)           # 收盤離前高還差幾點（負的＝已經過前高）
            s = {"dir": d, "name": f"2p_{h[i]['t']}", "level": px, "lt": h[i]["t"], "t": bar["t"], "ext": stop, "ext_t": None,
                 "pierce": 0, "n": 0, "tier": "二攻"}
            lines = ["🔻 二次上攻量縮" if up else "🔺 二次下殺量縮", "留意做空" if up else "留意做多", "級別 二次上攻" if up else "級別 二次下殺",
                     f"前{'高' if up else '低'} {_at(px, h[i]['t'])}", f"　出量 {v1 / (sum(base) / len(base)):.1f} 倍均量",
                     f"這次{'上攻' if up else '下殺'}量 {v2 / v1:.1f} 倍前次",
                     f"收盤 {_at(bar['c'], bar['t'])}",
                     (f"離前{'高' if up else '低'} {gap:.0f} 點" if gap >= 0 else f"已過前{'高' if up else '低'} {-gap:.0f} 點"),
                     f"參考區 前{'高下' if up else '低上'} 30～{near} 點"]
            out.append(self._pat_card(s, bar, lines))
            self.p2.append({"dir": d, "stop": stop, "age": 0})
        return out

    def _find_box(self):
        """用「最近完成的這根之前」的 5 分K 往回找箱型：從上一根往回延伸，直到高低差超過 FUT_BOX_MAX_W 為止（至少 FUT_BOX_MIN_BARS 根），
        而且箱型前面 FUT_BOX_PRE 根內要有衝刺（高低差 ≥ FUT_BOX_RUSH，箱型寬度 ≤ 衝刺幅度 × FUT_BOX_RATIO）。
        回傳 {"hi","lo","j"（箱型第一根的位置）,"bars","rush","down"（衝刺向下）} 或 None"""
        h = self.hist[:-1]
        if len(h) < _cfg("FUT_BOX_MIN_BARS", 10) + 6:
            return None
        maxw = _cfg("FUT_BOX_MAX_W", 650)
        hi, lo, j = h[-1]["h"], h[-1]["l"], len(h) - 1
        for k in range(len(h) - 2, -1, -1):
            nh, nl = max(hi, h[k]["h"]), min(lo, h[k]["l"])
            if nh - nl > maxw:
                break
            hi, lo, j = nh, nl, k
        rs = sorted(x["h"] - x["l"] for x in h[j:])
        med = rs[len(rs) // 2]
        vv = sorted(x["v"] for x in h[j:] if x.get("v"))
        vmed = vv[len(vv) // 2] if vv else None
        while j < len(h) - 1 and ((h[j]["h"] - h[j]["l"]) > _cfg("FUT_BOX_BIGBAR", 2.2) * max(med, 1)
                                  or (vmed and h[j].get("v") and h[j]["v"] > _cfg("FUT_BOX_BIGVOL", 2.5) * vmed)):
            j += 1                                              # 開頭那幾根還在衝刺的大K棒／爆量棒不算箱型
        seg = h[j:]
        hi, lo = max(x["h"] for x in seg), min(x["l"] for x in seg)
        if len(seg) < _cfg("FUT_BOX_MIN_BARS", 10):
            return None
        pre = h[max(0, j - _cfg("FUT_BOX_PRE", 18)):j]
        if len(pre) < 4:
            return None
        ph, pl = max(pre, key=lambda b: b["h"]), min(pre, key=lambda b: b["l"])
        rush = ph["h"] - pl["l"]
        if rush < _cfg("FUT_BOX_RUSH", 250) or (hi - lo) > _cfg("FUT_BOX_RATIO", 0.7) * rush:
            return None
        return {"hi": hi, "lo": lo, "j": j, "bars": len(seg), "rush": rush, "down": (hi + lo) / 2 < (ph["h"] + pl["l"]) / 2}      # 箱型在衝刺幅度的下半＝向下衝刺，上半＝向上

    def _box_sweep(self, bar, skey, ready, last):
        """衝刺後的箱型盤整：箱內先有一次「碰到上（下）緣的放量」，之後這根又放量刺破上（下）緣、收盤收回箱內 → 提醒。同一個箱緣只提醒一次"""
        out = []
        if not bar.get("v"):
            return out
        box = self._find_box()
        if not box:
            return out
        h = self.hist[:-1]
        seg = h[box["j"]:]
        vs = [b["v"] for b in seg if b.get("v")]
        if len(vs) < 6:
            return out
        avg = sum(vs) / len(vs)
        volx = _cfg("FUT_BOX_VOL", 1.3)
        if bar["v"] < volx * avg:
            return out
        touch, gap, mn = _cfg("FUT_BOX_TOUCH", 15), _cfg("FUT_BOX_GAP", 3), _cfg("FUT_SWEEP_MIN", 3)
        done = self.__dict__.setdefault("_box_done", set())
        early = seg[:max(0, len(seg) - gap)]                      # 第一次出量要在這根之前至少 gap 根
        for d in ("short", "long"):
            up = d == "short"
            edge = box["hi"] if up else box["lo"]
            pierce = (bar["h"] - edge) if up else (edge - bar["l"])
            if pierce < mn or ((bar["c"] > edge) if up else (bar["c"] < edge)):      # 要刺破至少 mn 點，而且收盤收回箱內
                continue
            firsts = [b for b in early if b.get("v") and b["v"] >= volx * avg and ((b["h"] >= edge - touch) if up else (b["l"] <= edge + touch))]
            if not firsts:
                continue
            key = (skey, d, round(edge / 10))
            if key in done or not ready(("box", d)):
                continue
            done.add(key)
            last[("box", d)] = self.nbars
            f = firsts[0]
            rdown = box["down"]
            same = (up and rdown) or ((not up) and not rdown)
            s = {"dir": d, "name": f"box_{bar['t']}", "level": edge, "ext": bar["h"] if up else bar["l"], "ext_t": bar["t"], "pierce": pierce, "n": 0,
                 "tier": "箱型", "t": bar["t"]}
            out.append(self._pat_card(s, bar, [
                "🔻 箱型上緣 第二次出量" if up else "🔺 箱型下緣 第二次出量", "留意做空" if up else "留意做多",
                f"前面衝刺{'向下' if rdown else '向上'} {box['rush']:.0f} 點", f"　{'順' if same else '逆'}衝刺方向",
                f"箱型 {f0(box['lo'])}～{f0(box['hi'])}", f"　共 {box['bars']} 根（{box['bars'] * 5} 分鐘）",
                f"第1次出量 {_hm(f['t'])} {f0(f['h'] if up else f['l'])}",
                f"這根{'刺破' if up else '跌破'} {pierce:.0f} 點", f"　量 {bar['v'] / avg:.1f} 倍箱內均量",
                f"收盤收回 {f0(bar['c'])}"]))
        return out

    def _break_log(self, bar, skey, ready, last):
        """全日低點＝夜盤已結束的那段（td_lo）＋本盤到上一根為止（含重啟補上的）。低點要形成至少 FUT_BREAK_AGE 根（預設 6＝30 分鐘）才算「站穩的低點」，
        不然只是一路下殺中的連續創低。收盤跌破它 FUT_BREAK_MIN 點以上就記一筆：進場價＝這根收盤；
        停損遠＝最近 FUT_BREAK_FAR 根（預設 12）的最高點，近＝最近 FUT_BREAK_NEAR 根（預設 3）的最高點"""
        prev, cur_i = self.hist[:-1], len(self.hist) - 1
        age, mn = _cfg("FUT_BREAK_AGE", 6), _cfg("FUT_BREAK_MIN", 3)
        done = self.__dict__.setdefault("_brk_done", set())
        for d in ("short", "long"):
            dn = d == "short"                                   # short＝跌破低點追空；long＝站上高點追多
            cands = []                                          # (價位, 是不是已經站穩, 形成時間)
            pick = (lambda b: b["l"]) if dn else (lambda b: b["h"])
            better = min if dn else max
            if prev:
                i = better(range(len(prev)), key=lambda k: (pick(prev[k]), k if dn else -k))
                cands.append((pick(prev[i]), cur_i - i >= age, prev[i]["t"]))
            td = self.levels.get("td_lo" if dn else "td_hi")
            if td is not None:
                cands.append((td, True, self.level_t.get("td_lo" if dn else "td_hi")))
            if self.seed_key == skey:
                sd = self.seed_lo if dn else self.seed_hi
                if sd is not None:
                    cands.append((sd, True, None))
            if not cands:
                continue
            lvl = better(c[0] for c in cands)
            lvl_t = next(c[2] for c in cands if c[0] == lvl)
            if not any(c[1] for c in cands if c[0] == lvl):     # 全日低（高）是剛剛才創的：連續下殺，不算站穩後被跌破
                continue
            if not ((bar["c"] <= lvl - mn) if dn else (bar["c"] >= lvl + mn)):
                continue
            key = (skey, d, lvl)
            if key in done or not ready(("brk", d)):
                continue
            done.add(key)
            last[("brk", d)] = self.nbars
            far_n, near_n = _cfg("FUT_BREAK_FAR", 12), _cfg("FUT_BREAK_NEAR", 3)
            seg = self.hist[-far_n:]
            ext = max(b["h"] for b in seg) if dn else min(b["l"] for b in seg)
            nseg = self.hist[-near_n:]
            near = max(b["h"] for b in nseg) if dn else min(b["l"] for b in nseg)
            s = {"dir": d, "name": f"brk_{bar['t']}", "level": lvl, "ext": ext, "near": near, "pierce": abs(bar["c"] - lvl),
                 "n": 0, "tier": "破", "t": bar["t"], "lt": lvl_t}
            self._trend_tag(s, dn, bar)
            self.journal.opened(s, bar, None)
            self.journal.confirmed(s, bar)


# ───────────── 報價 ─────────────
TRACK = {"sid": None}              # 使用者選擇追蹤的合約（例 "TXFL6"＝12 月）；None＝近月（到期自動換下一個月）


def pick_track(ql, now):
    """要追蹤的合約的報價：使用者有選就用那一個（還沒到期才算），沒選或找不到就用近月"""
    near = G.pick_near(ql, now)
    sid5 = TRACK.get("sid")
    if not sid5:
        return near
    cands = []
    for x in ql:
        sid = str(x.get("SymbolID", ""))
        if sid.startswith(sid5) and re.fullmatch(r"TXF[A-L]\d-[FM]", sid) and G._num(x.get("CLastPrice")):
            ex = G.expiry_of(sid, now)
            if ex is not None and (ex < now.date() or (ex == now.date() and (now.hour, now.minute) >= (13, 30))):
                continue
            cands.append(x)
    return max(cands, key=lambda x: G._num(x.get("CTotalVolume")) or 0) if cands else near


_MIS = {"s": None}
_MIS_HEAD = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
             "Accept": "application/json, text/plain, */*", "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
             "Content-Type": "application/json;charset=UTF-8", "Origin": "https://mis.taifex.com.tw",
             "Referer": "https://mis.taifex.com.tw/futures/"}


def _mis_session():
    """像瀏覽器一樣：完整的標頭、先逛一次首頁拿 cookie、之後重複使用同一個連線。以前只送 'Mozilla/5.0'，容易被期交所前面的防護層當成機器人（回 520／403）"""
    s = _MIS["s"]
    if s is None:
        s = requests.Session()
        s.headers.update(_MIS_HEAD)
        try:
            s.get("https://mis.taifex.com.tw/futures/", timeout=10, headers={"Accept": "text/html,application/xhtml+xml,*/*"})
        except Exception:
            pass                                          # 首頁逛不到不要緊，API 照打
        _MIS["s"] = s
    return s


def quote_full(now=None, mt=None):
    """近月台指期：{last, high, low, vol}（高低、累計成交量都是這個盤到目前為止）；沒開盤回 None。mt 可指定盤別"""
    now = now or datetime.now(TZ)
    mt = mt or G.session_of(now)
    if mt is None:
        return None
    body = {"MarketType": mt, "SymbolType": "F", "KindID": "1", "CID": "TXF",
            "ExpireMonth": "", "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"}
    s = _mis_session()
    try:
        r = s.post(G.MIS_URL, json=body, timeout=15)
        r.raise_for_status()
        j = r.json()
    except Exception:
        _MIS["s"] = None                                 # 出錯就丟掉這個連線（含 cookie），下次重新建一個
        raise
    if str(j.get("RtCode")) != "0":
        raise ValueError(f"期交所回應異常：{j.get('RtMsg')}")
    ql = (j.get("RtData") or {}).get("QuoteList") or []
    q = pick_track(ql, now)
    if q is None:
        raise ValueError("查無報價")
    others = {}                                          # 其他月份合約的最新價（代碼前 5 碼＝月份）：算價差、換月用
    hl, refs = {}, {}                                    # 每個月份合約這個盤到目前的高低、期交所的參考價（＝昨日結算價）
    for x in sorted(ql, key=lambda x: G._num(x.get("CTotalVolume")) or 0):
        sid = str(x.get("SymbolID", ""))
        if re.fullmatch(r"TXF[A-L]\d-[FM]", sid):
            h_, l_, r_ = G._num(x.get("CHighPrice")), G._num(x.get("CLowPrice")), G._num(x.get("CRefPrice"))
            if h_ and l_:
                hl[sid[:5]] = (h_, l_)
            if r_:
                refs[sid[:5]] = r_
        if sid[:5] != str(q.get("SymbolID"))[:5] and re.fullmatch(r"TXF[A-L]\d-[FM]", sid) and G._num(x.get("CLastPrice")):
            others[sid[:5]] = G._num(x.get("CLastPrice"))
    return {"last": G._num(q.get("CLastPrice")), "high": G._num(q.get("CHighPrice")), "low": G._num(q.get("CLowPrice")),
            "vol": G._num(q.get("CTotalVolume")), "ts": quote_time(q.get("CTime"), now),
            "sid": str(q.get("SymbolID", "")), "others": others, "hl": hl, "refs": refs}


def quote_time(ct, now):
    """期交所給的最後成交時間（HHMMSS）→ datetime；跨午夜時往前一天。格式不對回 None"""
    t = str(ct or "").strip()
    if len(t) < 6 or not t[:6].isdigit():
        return None
    try:
        ts = now.replace(hour=int(t[:2]), minute=int(t[2:4]), second=int(t[4:6]), microsecond=0)
    except ValueError:
        return None
    if ts - now > timedelta(hours=12):                 # 例如現在 00:00:02、成交時間 23:59:58
        ts -= timedelta(days=1)
    return ts


# ───────────── 關鍵價位：存檔與開機時補算 ─────────────
def quote_official(now=None):
    """日盤收盤後（13:45～13:55）：再用日盤代碼抓一次，取期交所的收盤價；抓不到回 None"""
    now = now or datetime.now(TZ)
    q = quote_full(now, mt="0")
    return q["last"] if q and q.get("last") is not None else None


def load_levels(now=None):
    now = now or datetime.now(TZ)
    try:
        with open(LEVEL_FILE, encoding="utf-8") as f:
            j = json.load(f)
        if now - datetime.fromisoformat(j["asof"]) < timedelta(days=4):
            return {k: v for k, v in j["levels"].items() if k in STORED or k in ("pivot", "days", "track", "track_day", "nx")}
    except Exception:
        pass
    return {}


def save_levels(levels, now=None):
    now = now or datetime.now(TZ)
    try:
        with open(LEVEL_FILE, "w", encoding="utf-8") as f:
            json.dump({"asof": now.isoformat(), "levels": levels}, f)
    except Exception:
        pass


def fetch_zip(d):
    for _ in range(2):
        try:
            r = requests.get(ZIP_URL.format(d=d.strftime("%Y_%m_%d")), headers=HEAD, timeout=90)
            return r.content if (r.status_code == 200 and r.content.startswith(b"PK")) else None
        except Exception as e:
            print("期交所每日檔下載失敗：", repr(e)[:80], flush=True)
    return None


def seed_levels(now, fetch=fetch_zip, files=3):
    """機器人剛啟動、沒有存檔時：從期交所最近幾天的逐筆檔，算出最近幾個完整的日盤／夜盤高低，
    回傳 {"days": {交易日: {n_hi, n_lo（夜盤）, d_hi, d_lo, d_c（日盤，含收盤）}}}。夜盤算進隔天的交易日。
    一行一行讀、不把整個檔案放進記憶體（Render 只有 512MB）"""
    seg = {}                                      # {(盤別, 起算日, 到期月): [高, 低]}
    lastt, lastp = {}, {}
    vw = {}                                       # {(日, 到期月): [價×量 合計, 量 合計]}：收盤前 1 分鐘（13:44～13:45）＝每日結算價（看盤軟體的「收」）
    tail = {}                                     # {(起算日, 到期月): 夜盤跨午夜之後最晚的成交時間}，要到 04:30 以後才算夜盤資料齊了
    got, d = 0, now.date()
    for _ in range(8):
        if got >= files:
            break
        raw = fetch(d)
        d -= timedelta(days=1)
        if raw is None:
            continue
        got += 1
        z = zipfile.ZipFile(io.BytesIO(raw))
        with z.open(z.namelist()[0]) as fh:
            rd = csv.reader(io.TextIOWrapper(fh, encoding="cp950", errors="replace"))
            next(rd, None)
            for row in rd:
                try:
                    if len(row) < 6 or row[1].strip() != "TX" or "/" in row[2]:
                        continue
                    t, px, day = int(row[3].strip()), float(row[4].strip()), datetime.strptime(row[0].strip(), "%Y%m%d").date()
                except ValueError:
                    continue
                if 84500 <= t <= 134500:
                    k = ("0", day, row[2].strip())
                    if t >= lastt.get(k, 0):
                        lastt[k], lastp[k] = t, px          # 日盤最後一筆成交價（沒有結算價時才用）
                    if t >= 134400:
                        try:
                            q_ = float(row[5].strip())
                        except ValueError:
                            q_ = 0
                        if q_ > 0:
                            a_ = vw.setdefault((day, row[2].strip()), [0.0, 0.0])
                            a_[0] += px * q_
                            a_[1] += q_
                elif t >= 150000:
                    k = ("1", day, row[2].strip())
                elif t < 50000:
                    k = ("1", day - timedelta(days=1), row[2].strip())
                    tail[(k[1], k[2])] = max(tail.get((k[1], k[2]), 0), t)
                else:
                    continue
                v = seg.get(k)
                if v is None:
                    seg[k] = [px, px, _b5(t), _b5(t)]
                else:
                    if px > v[0]:
                        v[0], v[2] = px, _b5(t)
                    if px < v[1]:
                        v[1], v[3] = px, _b5(t)
    per = {}                                      # {到期月: {(盤別, 起算日): (高, 低, 高時間, 低時間)}}，只收已經結束、資料齊的盤
    for (sk, day, exp), (hi, lo, hit, lot) in seg.items():
        end = datetime(day.year, day.month, day.day, 13, 45, tzinfo=TZ) if sk == "0" else datetime(day.year, day.month, day.day, 5, 0, tzinfo=TZ) + timedelta(days=1)
        if end > now:
            continue
        if sk == "1" and tail.get((day, exp), 0) < 43000:           # 夜盤後半段的檔案還沒出來：不是完整的夜盤，不用
            continue
        per.setdefault(exp, {})[(sk, day)] = (hi, lo, hit, lot)

    def build(exp):
        out = {}
        for (sk, day), (hi, lo, hit, lot) in per.get(exp, {}).items():
            if sk == "0":                                          # 日盤 → 當天
                rec = out.setdefault(day.isoformat(), {})
                rec["d_hi"], rec["d_lo"], rec["d_hi_t"], rec["d_lo_t"] = hi, lo, hit, lot
                v = vw.get((day, exp))
                if v and v[1] > 0:
                    rec["d_c"] = float(round(v[0] / v[1]))         # 每日結算價（收盤前 1 分鐘成交量加權平均）
                elif ("0", day, exp) in lastp:
                    rec["d_c"] = lastp[("0", day, exp)]
            else:                                                  # 夜盤 → 隔天的交易日
                rec = out.setdefault(G.trade_day(datetime(day.year, day.month, day.day, 15, 0, tzinfo=TZ)), {})
                rec["n_hi"], rec["n_lo"], rec["n_hi_t"], rec["n_lo_t"] = hi, lo, hit, lot
        return out

    by_exp = {e: build(e) for e in per}
    days = {}                                                      # 預設：每個盤用「最近月」（同一天有兩個到期月時）
    for e in sorted(by_exp, reverse=True):                         # 先放遠月、再用近月蓋掉，近月優先
        for dd, rec in by_exp[e].items():
            days.setdefault(dd, {}).update(rec)
    out = {"days": days} if days else {}
    if by_exp:
        out["by_exp"] = by_exp
    return out


# ───────────── 背景執行 ─────────────
def parse_manual(txt):
    """'day_hi=44250,day_lo=42521' → {'day_hi': 44250.0, 'day_lo': 42521.0}；格式不對的略過"""
    out = {}
    for part in (txt or "").replace("，", ",").split(","):
        k, _, v = part.partition("=")
        k = k.strip()
        k = ALIAS.get(k, k)
        try:
            if k in NAMES:
                out[k] = float(v.strip().replace(",", ""))
        except ValueError:
            pass
    return out


def card(lines):
    w = max(max(cells(l) for l in lines) + 4, 18)
    import html
    return "<pre>" + "\n".join(html.escape(l) + " " * (w - cells(l)) for l in lines) + "</pre>"


class Runner:
    """每次呼叫 step() 做一次：抓價、組 5 分K、判斷、通知。send(lines) 由外面決定怎麼傳"""

    def __init__(self, send, quote=quote_full, seed=seed_levels, official=quote_official):
        self.send, self.quote, self.seed, self.official = send, quote, seed, official
        self._off_day = None                                    # 日盤剛收盤、還在等官方收盤價的交易日
        self.bb = BarBuilder()
        self.eng = Engine(load_levels())
        self.eng.pivot = self.eng.pivot or None
        if _cfg("FUT_LOG_ON", True):
            self.eng.journal = Journal()
        self.seeded = False
        self._bf_at, self._bf_n = None, 0                       # 補抓上個交易日資料：上次嘗試時間、已嘗試幾次
        self.hello = False
        lv0 = load_levels()
        if lv0.get("track") and lv0.get("track_day") == G.trade_day(datetime.now(TZ)):
            TRACK["sid"] = lv0["track"]                          # 重啟後恢復使用者選的合約（只限同一個交易日）
        self.errs, self.err_since, self.err_told = 0, None, False
        self.blocked = 0                                        # 連續被期交所擋（403／429）的次數
        self.near_sid = None                                    # 目前近月合約代碼（換月偵測用）
        self.nx = (load_levels().get("nx") or {})               # 今天夜盤各月份合約的高低 {"day":交易日, 月份代碼:[高,低]}：換月時直接用新合約自己的夜盤高低
        self.by_exp = None                                      # 期交所檔案算出的各到期月歷史高低收（換月時用，第一次要用才抓）
        self.px, self.px_at = {}, None                          # 上一次各月份合約的最新價 {代碼前5碼: 價}（算換月價差用）
        self._switch_req = None                                 # 使用者剛按了切換追蹤合約
        self._exp_sent = set()                                  # 合約到期提醒已送過的 (日期, 種類)
        self.last_q = None
        self.last_at = None

    def _save(self, now):
        save_levels({**self.eng.levels, "days": self.eng.days, **({"pivot": self.eng.pivot} if self.eng.pivot else {}),
                     **({"track": TRACK["sid"], "track_day": G.trade_day(now)} if TRACK.get("sid") else {}),
                     **({"nx": self.nx} if self.nx else {})}, now)

    def level_lines(self, now=None):
        """目前所有價位，給「期貨→行情」和開機卡片用。照時間分組、組與組之間空一行"""
        now = now or datetime.now(TZ)
        sess = G.session_of(now)
        lv = self.eng.levels
        G_ = []                                                  # 每一組是一個 list
        if self.last_q and self.last_q.get("last") is not None and sess is not None:
            G_.append([f"現價 {f0(self.last_q['last'])}"])
        if sess is not None and self.bb.hi is not None and self.bb.lo is not None:
            hi, lo, title = self.bb.hi, self.bb.lo, "今夜盤"
            if sess == "0":                                       # 日盤：今日全天＝昨夜盤＋今日日盤到目前
                title = "今日日盤"
                if "td_hi" in lv and "td_lo" in lv:
                    hi, lo, title = max(hi, lv["td_hi"]), min(lo, lv["td_lo"]), "今日全天"
            G_.append([title, f"高 {f0(hi)}", f"低 {f0(lo)}"])
        if "or_hi" in lv and "or_lo" in lv:
            G_.append(["開盤30分", f"高 {f0(lv['or_hi'])}", f"低 {f0(lv['or_lo'])}"])
        pv = self.eng.prev
        if pv:                                                    # 上個交易日＝前夜盤＋日盤，含收盤
            g = ["上個交易日", f"高 {f0(pv['hi'])}", f"低 {f0(pv['lo'])}"]
            if pv.get("c") is not None:
                g.append(f"收 {f0(pv['c'])}")
            G_.append(g)
        if self.eng.pivot:
            G_.append([f"多空分界 {f0(self.eng.pivot)}", "（高低收 平均）"])
        if sess is None:
            G_.insert(0, ["目前沒開盤"])
        L = []
        for g in G_:
            if L:
                L.append("")
            L += g
        return L

    def ensure_levels(self, now):
        if self.seeded:
            return
        self.seeded = True
        manual = parse_manual(os.getenv("SWEEP_LEVELS", ""))
        if manual:                                  # 手動指定的價位（例：期交所檔案還沒出來時用）
            self.eng.manual = manual
            self.eng.levels.update(manual)
            print("掃蕩關鍵價位（手動）：", manual, flush=True)
        if "prev_hi" not in self.eng.levels or not self.eng.pivot:
            try:
                got = self.seed(now) or {}
                for day, rec in (got.get("days") or {}).items():     # 已經記錄的欄位不蓋掉，只補沒有的
                    cur = self.eng.days.setdefault(day, {})
                    for k, v in rec.items():
                        cur.setdefault(k, v)
                if got.get("days"):
                    self.eng.refresh(G.trade_day(now))
                self._save(now)
                print("掃蕩關鍵價位：", {NAMES[k]: v for k, v in self.eng.levels.items()}, "基準價", self.eng.pivot, flush=True)
            except Exception as e:
                print("掃蕩關鍵價位補算失敗：", repr(e)[:120], flush=True)

    @staticmethod
    def _last_day_close(now):
        """最近一個「日盤已經收完」的交易日（平日 13:45 之後算今天，否則往前找上一個平日）"""
        d = now.date()
        if (now.hour, now.minute) < (13, 45):
            d -= timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        return d.isoformat()

    def _backfill(self, now):
        """機器人在日盤收盤（13:45）前後重啟（例如更新程式），那天日盤的高低收沒有記到，「上個交易日」就會停在前一天。
        發現最近收完的日盤沒有紀錄，就從期交所逐筆檔補（檔案還沒出來就稍後再試：前 6 次每 10 分鐘，之後每小時）"""
        day = self._last_day_close(now)
        if (self.eng.days.get(day) or {}).get("d_hi") is not None:
            self._bf_n = 0
            return
        wait = 600 if self._bf_n < 6 else 3600
        if self._bf_at is not None and (now - self._bf_at).total_seconds() < wait:
            return
        self._bf_at, self._bf_n = now, self._bf_n + 1
        try:
            got = self.seed(now) or {}
        except Exception as e:
            print("補抓上個交易日失敗：", repr(e)[:120], flush=True)
            return
        filled = False
        for dd, rec in (got.get("days") or {}).items():
            cur = self.eng.days.setdefault(dd, {})
            for k, v in rec.items():
                if cur.get(k) is None:
                    cur[k] = v
                    filled = True
        if filled:
            self.eng.refresh(G.trade_day(now))
            self._save(now)
            print("已補上個交易日：", self.eng.prev, flush=True)

    def step(self, now=None):
        """回傳這一次送出的提醒數（測試用）；沒開盤時回 -1"""
        now = now or datetime.now(TZ)
        n = 0
        self.ensure_levels(now)
        self._backfill(now)
        if G.session_of(now) is None:
            self._official_close(now)
            fl = self.bb.flush()
            if fl:
                bars, sess, hi, lo = fl
                for b in bars:
                    for lines in self.eng.on_bar(b):
                        self.send(lines)
                        n += 1
                self.eng.events = []
                hi_t = max(bars, key=lambda b: b["h"])["t"] if bars else None
                lo_t = min(bars, key=lambda b: b["l"])["t"] if bars else None
                if self.eng.close_session(sess, hi, lo, hi_t=hi_t, lo_t=lo_t):
                    self._save(now)
                    if sess == "0":
                        self._off_day = G.trade_day(now)            # 等官方收盤價
            return -1 if n == 0 else n
        q = self.quote(now)
        self.last_q, self.last_at = q, now
        if _cfg("FUT_EXPIRY_ON", True):
            try:
                n += self._roll_check(now, q) + self._expiry_notes(now, q)
            except Exception as e:
                print("合約到期提醒失敗：", repr(e)[:120], flush=True)
        if not self.hello and q.get("last") is not None:        # 開機後第一次抓到報價：私訊你一張「運作中」卡片
            self.hello = True
            self.last_q = q
            L = ["✅ 掃蕩提醒運作中", "盤中高低 " + ("有" if q.get("high") is not None and q.get("low") is not None else "沒有（針會漏）")]
            self.bb.hi, self.bb.lo = (self.bb.hi if self.bb.hi is not None else q.get("high")), (self.bb.lo if self.bb.lo is not None else q.get("low"))
            gone = self.eng.retire_passed(G.trade_day(now), G.session_of(now), self.bb.hi, self.bb.lo)
            if gone:
                print("重啟後視為已用掉的價位：", [NAMES[k] for k in gone], flush=True)
            sess_now = G.session_of(now)
            start = now.replace(hour=8 if sess_now == "0" else 15, minute=45 if sess_now == "0" else 0, second=0, microsecond=0)
            if sess_now == "1" and now.hour < 15:
                start -= timedelta(days=1)
            if sess_now is not None and (now - start) >= timedelta(minutes=30) and self.bb.hi is not None and self.bb.lo is not None:
                self.eng.seed_session(G.trade_day(now), sess_now, self.bb.hi, self.bb.lo)
            L += self.level_lines(now) or ["關鍵價位 還沒有"]
            self.send(L)
            n += 1
        for b in self.bb.feed(now, q):
            for lines in self.eng.on_bar(b):
                if b.get("gap", 0) >= GAP_WARN:                 # 這根K棒抓價斷過：價位可能不準，直接寫在卡片上
                    lines = list(lines) + [f"⚠️ 報價曾斷 {b['gap']:.0f} 秒", "價位可能有誤差"]
                self.send(lines)
                n += 1
        try:
            n += self._handle_events() + self._near_check(now, q) + self._hl_check(now, q)
        except Exception as e:
            print("持倉提醒失敗：", repr(e)[:100], flush=True)
        return n

    # ───────────── 合約到期（結算日）提醒與換月 ─────────────
    @staticmethod
    def _sid_name(sid):
        """TXFK6-F → ('11 月', 'TXFK6')；看不懂回 (sid, sid)"""
        try:
            return f"{G.MONTH_CODE.index(sid[3]) + 1} 月", sid[:5]
        except Exception:
            return sid, sid

    @staticmethod
    def _sp_text(sp, a, b):
        """價差一句話：『12月比11月 高 85 點』"""
        return None if sp is None else f"{b}月比{a}月 {'高' if sp >= 0 else '低'} {abs(sp):.0f} 點"

    def _sends(self, L, kb=None):
        self.send(L, kb) if kb else self.send(L)

    def _front(self, now):
        """報價裡還沒到期的合約，依到期日排：[(到期日, 代碼前5碼)]，第一個＝前月（結算日當天就是要到期的那個）"""
        out = []
        for sid5 in self.px:
            ex = G.expiry_of(sid5, now)
            if ex is not None and (ex > now.date() or (ex == now.date() and (now.hour, now.minute) < (13, 30))):
                out.append((ex, sid5))
        return sorted(out)

    def set_track(self, sid5):
        """使用者按了「追蹤 N 月」（從別的執行緒呼叫）。回傳一句話給按鈕的小提示"""
        if not re.fullmatch(r"TXF[A-L]\d", str(sid5)):
            return "合約代碼不對"
        if sid5 == self.near_sid:
            return f"已經在追蹤 {self._sid_name(sid5)[0]}"
        if sid5 not in self.px:
            return "目前報價裡沒有這個合約"
        fr = self._front(datetime.now(TZ))
        TRACK["sid"] = None if (fr and fr[0][1] == sid5) else sid5      # 選前月＝回到「近月」，到期自動換下一個月
        self._switch_req = True
        return f"好，改追蹤 {self._sid_name(sid5)[0]}（下一次報價生效）"

    @staticmethod
    def _exp6(sid5, now):
        """TXFL6 → '202612'（跟期交所逐筆檔的到期月份欄一致）；看不懂回 None"""
        d = G.expiry_of(str(sid5) + "-F", now)
        return d.strftime("%Y%m") if d else None

    def _record_night(self, now, q):
        """夜盤期間，隨時記下每個月份合約的夜盤高低（期交所給的是這個盤到目前的高低）：之後換成另一個月份時直接用它自己的"""
        if G.session_of(now) != "1":
            return
        day = G.trade_day(now)
        if self.nx.get("day") != day:
            self.nx = {"day": day}
        for k, (h, l) in (q.get("hl") or {}).items():
            self.nx[k] = [h, l]

    def _ref_fix(self, now, q, sid5):
        """日盤開盤後：期交所的參考價＝上個交易日的結算價（看盤軟體的昨收）。跟記下的昨收不同就改成它（每天一次）"""
        day = G.trade_day(now)
        if G.session_of(now) != "0" or getattr(self, "_ref_day", None) == day:
            return
        r, last = (q.get("refs") or {}).get(sid5), q.get("last")
        if not r or not last or abs(r - last) / last > 0.12:
            return
        self._ref_day = day
        pv = self.eng.prev
        g = self.eng.days.get(pv["day"]) if pv else None
        if not g or g.get("d_c") is None or abs(g["d_c"] - r) > 300 or round(g["d_c"]) == round(r):
            return
        print("昨收校正：", g["d_c"], "→ 期交所參考價", r, flush=True)
        g["d_c"] = float(r)
        self.eng.refresh(day)
        self._save(now)

    def _by_exp_data(self, now):
        if self.by_exp is None:
            try:
                self.by_exp = (self.seed(now) or {}).get("by_exp") or {}
            except Exception as e:
                print("抓各合約歷史高低收失敗：", repr(e)[:100], flush=True)
                self.by_exp = {}
        return self.by_exp

    def _rebase(self, now, sid5, sp):
        """追蹤的合約換了：昨高低收（和今日夜盤高低）改成新合約自己的實際值；找不到的才用價差 sp 換算。回傳 (用到實際值, 用到換算值)"""
        bx = self._by_exp_data(now).get(self._exp6(sid5, now)) or {}
        today = G.trade_day(now)
        real = est = False
        for dd, g in self.eng.days.items():
            r = bx.get(dd) or {}
            for k in ("n_hi", "n_lo", "d_hi", "d_lo", "d_c"):
                if g.get(k) is None:
                    continue
                if dd == today and k in ("n_hi", "n_lo") and sid5 in self.nx and self.nx.get("day") == today:
                    g[k] = self.nx[sid5][0 if k == "n_hi" else 1]        # 今天夜盤：用新合約自己記下的夜盤高低
                    real = True
                elif r.get(k) is not None:
                    g[k] = r[k]
                    if k + "_t" in r:
                        g[k + "_t"] = r[k + "_t"]
                    real = True
                elif sp is not None:
                    g[k] += sp
                    est = True
        if sp is not None:
            for k in ("or_hi", "or_lo"):
                if k in self.eng.levels:
                    self.eng.levels[k] += sp
        self.eng.refresh(today)
        if sp is not None and self.eng.pivot and not real:
            pass
        return real, est

    def _roll_check(self, now, q):
        """每次抓價：記下各月份最新價；追蹤的合約變了（結算日 13:30 自然換月，或你按了切換）→ 把舊價位換算成新合約、送一張卡片"""
        sid5 = str(q.get("sid") or "")[:5]
        if not sid5:
            return 0
        self._record_night(now, q)
        self._ref_fix(now, q, sid5)
        prev, prev_at = self.px, self.px_at
        self.px, self.px_at = {sid5: q.get("last"), **(q.get("others") or {})}, now
        old, self.near_sid = self.near_sid, sid5
        user, self._switch_req = self._switch_req, None
        if not old or old == sid5 or G.session_of(now) is None:
            return 0
        sp = None
        if prev and prev_at and now - prev_at < timedelta(minutes=40) and prev.get(sid5) is not None and prev.get(old) is not None:
            sp = prev[sid5] - prev[old]
        o_nm, n_nm = self._sid_name(old), self._sid_name(sid5)
        L = ["🔁 已切換追蹤合約", f"現在追蹤 {n_nm[0]}", f"代碼 {n_nm[1]}"] if user else \
            ["🔄 近月合約換月", f"{o_nm[0]}合約已結算", f"現在交易 {n_nm[0]}", f"代碼 {n_nm[1]}"]
        if sp is not None:
            L.append(self._sp_text(sp, o_nm[0].split()[0], n_nm[0].split()[0]))
        real, est = self._rebase(now, sid5, sp)
        if real and not est:
            L += ["昨高低收、今日夜盤", f"已改用 {n_nm[0].replace(' ', '')} 自己的價位"]
        elif real and est:
            L += [f"昨高低收用 {n_nm[0].replace(' ', '')} 自己的價位", "今日夜盤高低是換算的", "可能有一點誤差"]
        elif sp is not None:
            L += ["昨高低、收盤、多空分界", f"已 {'+' if sp >= 0 else '-'}{abs(sp):.0f} 換算成 {n_nm[0].replace(' ', '')} 價位", "可能有誤差，請對照看盤軟體"]
        else:
            L += ["價差沒抓到", "昨高低等價位沒有換算", "請自己對照看盤軟體"]
        e = self.eng                                              # 本盤已累積的 5分K、波段都是舊合約價位，清掉重來
        e.hist, e.swings, e.shi, e.slo, e.pending, e.exc = [], [], [], [], [], {}
        self.bb.cur, self.bb.hi, self.bb.lo = None, q.get("high"), q.get("low")
        self._save(now)
        self._sends(L)
        return 1

    def _expiry_notes(self, now, q):
        """結算日前一天、當天早上、結算前 30 分鐘各提醒一次（每種每天只一次）。當天的兩張卡片附按鈕，可以選盤中要追蹤哪個月的合約"""
        sess = G.session_of(now)
        fr = self._front(now)
        if sess != "0" or len(fr) < 1:
            return 0
        ex, fsid = fr[0]
        d, hm = (ex - now.date()).days, (now.hour, now.minute)
        if d not in (0, 1) or hm < (8, 46) or hm >= (13, 30):
            return 0
        kind = "pre" if d == 1 else ("noon" if hm >= (13, 0) else "day")
        key = (now.date().isoformat(), kind)
        if key in self._exp_sent:
            return 0
        self._exp_sent.add(key)
        f_nm = self._sid_name(fsid)
        nsid = fr[1][1] if len(fr) > 1 else None
        n_nm = self._sid_name(nsid) if nsid else None
        nm_txt = n_nm[0] if n_nm else "下個月"
        L = {"pre": ["📅 明天是結算日", f"{f_nm[0]}合約 明天 13:30 到期"],
             "day": ["📅 今天是結算日", f"{f_nm[0]}合約 13:30 到期"],
             "noon": ["⏰ 30 分鐘後結算", f"{f_nm[0]}合約 13:30 到期"]}[kind]
        kb = None
        if kind == "pre":
            L += [f"明天 13:30 後 改交易 {nm_txt}", "有部位要先想好轉倉"]
        else:
            cur = self._sid_name(self.near_sid)[0] if self.near_sid else f_nm[0]
            L += [f"目前追蹤 {cur}", f"13:30 前 {f_nm[0]}、{nm_txt}都能交易", "夜盤只有新月合約", "要改追蹤哪個月，按下面按鈕"]
            if nsid:
                kb = [[{"text": f"追蹤 {f_nm[0]}", "callback_data": f"fut:{fsid}"},                  # 按鈕不打勾：目前追蹤哪個月，卡片上有寫
                       {"text": f"追蹤 {n_nm[0]}", "callback_data": f"fut:{nsid}"}]]
        if nsid and self.px.get(fsid) is not None and self.px.get(nsid) is not None:
            L.append("目前價差 " + self._sp_text(self.px[nsid] - self.px[fsid], f_nm[0].split()[0], n_nm[0].split()[0]))
        pos = self._positions()
        if pos and kind != "pre":
            qty = sum(int(p.get("qty") or 0) for p in pos)
            L += [f"你有 {len(pos)} 筆部位" + (f"（共 {qty} 口）" if qty else ""), "13:30 結算前要平倉或轉倉"]
        self._sends(L, kb)
        return 1

    def _official_close(self, now):
        """日盤收盤後 13:45～13:55 每 30 秒問一次期交所官方收盤價；拿到就取代最後成交價，記成上個交易日的收盤"""
        day = self._off_day
        if not day or not _cfg("FUT_CLOSE_OFFICIAL", True):
            return
        hm = (now.hour, now.minute)
        if hm > (13, 55):
            self._off_day = None
            return
        if hm < (13, 45):
            return
        try:
            px = self.official(now)
        except Exception as e:
            print("官方收盤價抓取失敗：", repr(e)[:100], flush=True)
            return
        if px is None:
            return
        self._off_day = None
        g = self.eng.days.setdefault(day, {})
        last = g.get("d_c")
        g["d_c"] = px
        self.eng.refresh(day)
        self._save(now)
        if last is not None and round(last) != round(px):
            self.send(["🧾 收盤價校正", f"最後成交 {f0(last)}", f"官方收盤 {f0(px)}",
                       f"上個交易日收盤已改成 {f0(px)}", f"多空分界 {f0(self.eng.pivot)}"])
        print("收盤價：最後成交", last, "官方", px, flush=True)

    @staticmethod
    @staticmethod
    def _positions():
        try:
            return G.get_state().get("positions") or []
        except Exception as e:
            print("讀取期貨部位失敗：", repr(e)[:80], flush=True)
            return []

    def _handle_events(self):
        """新的轉折低點（做多）／轉折高點（做空）出現：如果比目前停損更有利，提醒你要不要把停損上移（下移），由你決定"""
        evs, self.eng.events = self.eng.events, []
        if not evs or not _cfg("FUT_SWING_ALERT_ON", True):
            return 0
        pos = self._positions()
        if not pos:
            return 0
        price = (self.last_q or {}).get("last")
        n = 0
        for kind, level, t in evs:
            for p in pos:
                stop = p.get("stop")
                if kind == "low" and p["side"] == "多":
                    ok = (stop is None or level > stop) and (price is None or level < price)
                elif kind == "high" and p["side"] == "空":
                    ok = (stop is None or level < stop) and (price is None or level > price)
                else:
                    continue
                if not ok:
                    continue
                up = kind == "low"
                key = (p["kind"], p["side"], round(p["avg"]))
                last = self.__dict__.setdefault("_swing_last", {}).get(key)
                if stop is None:
                    if last is not None:
                        continue                                  # 沒設停損：已經提醒過一次，不再每個轉折都跳
                else:
                    ref = stop if last is None else (max(stop, last) if up else min(stop, last))
                    if (level - ref if up else ref - level) < _cfg("FUT_SWING_MIN_STEP", 30):
                        continue                                  # 比上次提醒（或目前停損）改善不到 N 點：不吵你
                self._swing_last[key] = level
                self.send([f"📍 新轉折{'低' if up else '高'}點", f"{p['side']} {p['kind']} {p['qty']}口", f"{t // 100:02d}:{t % 100:02d} 形成",
                           f"轉折{'低' if up else '高'}點 {f0(level)}", f"目前停損 {f0(stop) if stop is not None else '未設'}",
                           f"可考慮把停損{'上' if up else '下'}移", "按「期貨→停利/停損」改"])
                n += 1
        return n

    def _near_check(self, now, q):
        """有部位時：價格接近前高（做多）／前低（做空）FUT_NEAR_LEVEL 點內，提醒你考慮減碼或停利；每個價位只提醒一次"""
        if not _cfg("FUT_NEAR_ALERT_ON", True) or not q or q.get("last") is None:
            return 0
        pos = self._positions()
        price, near = q["last"], _cfg("FUT_NEAR_LEVEL", 30)
        sess, day = G.session_of(now), G.trade_day(now)
        cands = {"多": [(NAMES[k], v, self.eng.level_t.get(k)) for k, v in self.eng.levels.items() if k.endswith("_hi")],
                 "空": [(NAMES[k], v, self.eng.level_t.get(k)) for k, v in self.eng.levels.items() if k.endswith("_lo")]}
        hi_, lo_ = q.get("high"), q.get("low")                       # 本盤高低用期交所報價的（機器人重啟後，自己組的 5 分K 只有重啟之後的，會漏掉更高的高點）
        hb_ = lb_ = None
        if self.eng.hist:
            hb_ = max(self.eng.hist, key=lambda b: b["h"])
            lb_ = min(self.eng.hist, key=lambda b: b["l"])
        if (hi_ is None or lo_ is None) and self.eng.hist:
            hi_, lo_ = hb_["h"], lb_["l"]
        if hi_ is not None:
            cands["多"].append(("本盤前高", hi_, hb_["t"] if hb_ else None))
        if lo_ is not None:
            cands["空"].append(("本盤前低", lo_, lb_["t"] if lb_ else None))
        edge = _cfg("FUT_NEAR_MIN", 3)                               # 離本盤高低不到 3 點＝就在高低點上，那是「創高／創低」，不算接近
        sent = self.__dict__.setdefault("_near_sent", set())
        cool = self.__dict__.setdefault("_near_ts", {})
        n = 0
        if not pos:                                                  # 空手：提醒價格靠近前高前低，讓你留意建倉機會
            if not _cfg("FUT_FLAT_NEAR_ON", True):
                return 0
            ts = now.timestamp()
            if ts - getattr(self, "_flat_ts", 0) < _cfg("FUT_FLAT_COOL", 600):   # 冷卻：避免趨勢盤連發
                return 0
            pv = getattr(self.eng, "pivot", None)
            for side in ("多", "空"):
                for name, level, lt in cands[side]:
                    hi = side == "多"
                    gap = (level - price) if hi else (price - level)
                    key = ("flat", day, sess, name) if name.startswith("本盤") else ("flat", day, sess, name, level)
                    if (edge if name.startswith("本盤") else 0) <= gap <= near and key not in sent:
                        sent.add(key)
                        self._flat_ts = ts
                        L = [f"📍 空手 接近{'前高' if hi else '前低'}", f"{name} {f0(level)}"] + ([f"形成 {_hm(lt)}"] if lt is not None else []) + [f"現價 {f0(price)}", f"還差 {gap:.0f} 點"]
                        if pv:
                            L.append(f"多空分界 {f0(pv)}（{'偏多' if price > pv else '偏空'}）")
                        L.append("留意突破或被壓回" if hi else "留意跌破或撐住")
                        self.send(L)
                        return 1
            return 0
        for p in pos:
            for name, level, lt in cands.get(p["side"], []):
                gap = (level - price) if p["side"] == "多" else (price - level)
                live = name.startswith("本盤")                      # 本盤高低會一直被刷新：不要每換一個價位就再提醒
                key = (day, sess, p["side"], p["kind"], name) if live else (day, sess, p["side"], p["kind"], name, level)
                ck = (p["side"], p["kind"], name)
                if live and now.timestamp() - cool.get(ck, 0) < _cfg("FUT_NEAR_COOL", 1800):
                    continue
                if (edge if live else 0) <= gap <= near and key not in sent:
                    sent.add(key)
                    cool[ck] = now.timestamp()
                    hi = p["side"] == "多"
                    self.send([f"📍 接近{'前高' if hi else '前低'}", f"{p['side']} {p['kind']} {p['qty']}口", f"{name} {f0(level)}"] + ([f"形成 {_hm(lt)}"] if lt is not None else []) + [
                               f"現價 {f0(price)}", f"還差 {gap:.0f} 點", "可考慮減碼或停利"])
                    n += 1
        return n

    def _hl_check(self, now, q):
        """創本盤新高／新低：不管有沒有部位都提醒（空手也是在等進場）。
        開盤前 FUT_HL_WARM 分鐘只記錄；之後第一次突破馬上提醒，接著要再創高（低）FUT_HL_STEP 點以上才再提醒，
        並註明這次突破了哪些關鍵價位（上個交易日高、今日全天高、開盤30分高…）"""
        if not _cfg("FUT_HL_ON", True) or not q or q.get("high") is None or q.get("low") is None:
            return 0
        sess = G.session_of(now)
        if sess is None:
            return 0
        key = (G.trade_day(now), sess)
        hl = self.__dict__.setdefault("_hl", {})
        if key not in hl:
            hl.clear()
            start = now.replace(hour=8, minute=45, second=0, microsecond=0) if sess == "0" else now.replace(hour=15, minute=0, second=0, microsecond=0)
            if sess == "1" and now.hour < 15:
                start -= timedelta(days=1)
            hl[key] = {"start": start, "hi": q["high"], "lo": q["low"], "ready": False, "ah": None, "al": None}
        h = hl[key]
        if not h["ready"]:                                      # 暖機：只記錄，不提醒
            h["hi"], h["lo"] = q["high"], q["low"]
            if (now - h["start"]).total_seconds() >= _cfg("FUT_HL_WARM", 30) * 60:
                h["ready"] = True
            return 0
        step, n = _cfg("FUT_HL_STEP", 30), 0
        price = q.get("last")
        for up in (True, False):
            cur = q["high"] if up else q["low"]
            ref = h["ah" if up else "al"]
            if ref is None:
                ref = h["hi" if up else "lo"]
                trig = cur > ref if up else cur < ref
            else:
                trig = (cur - ref >= step) if up else (ref - cur >= step)
            if not trig:
                continue
            names = [NAMES[k] + " " + f0(v) + (f"（形成 {_hm(self.eng.level_t.get(k))}）" if self.eng.level_t.get(k) is not None else "") for k, v in self.eng.levels.items()
                     if k in (("prev_hi", "td_hi", "or_hi") if up else ("prev_lo", "td_lo", "or_lo")) and ((ref < v <= cur) if up else (cur <= v < ref))]
            L = [("🔺 創本盤新高" if up else "🔻 創本盤新低") if sess == "0" else ("🔺 創夜盤新高" if up else "🔻 創夜盤新低"),
                 f"{'新高' if up else '新低'} {f0(cur)}", f"{'上一個高' if up else '上一個低'} {f0(ref)}"]
            if price is not None:
                L.append(f"現價 {f0(price)}")
            for nm in names:
                L.append(f"突破 {nm}" if up else f"跌破 {nm}")
            self.send(L)
            h["ah" if up else "al"] = cur
            n += 1
        return n

    def _digest_check(self, now=None):
        """每分鐘最多看一次：週報／累積筆數到了就私訊統整"""
        j = self.eng.journal
        if j is None:
            return
        now = now or datetime.now(TZ)
        ts = now.timestamp()
        if ts - getattr(self, "_dg_ts", 0) < 60:
            return
        self._dg_ts = ts
        try:
            d = j.digest(now)
            if d:
                self.send([d[0]] + d[1])
        except Exception as e:
            print("掃蕩統整失敗：", repr(e)[:100], flush=True)

    def run(self):
        while True:
            try:
                r = self.step()
                if self.errs:
                    if self.err_told:                                # 之前有發過「抓不到」→ 恢復時告訴你一聲
                        try:
                            mins = (time.time() - self.err_since) / 60
                            self.send(["✅ 期貨報價已恢復", f"中斷約 {mins:.0f} 分鐘" if mins >= 1 else f"中斷約 {mins * 60:.0f} 秒", "中斷期間的 5分K 可能有缺"])
                        except Exception:
                            pass
                    self.errs, self.err_since, self.err_told = 0, None, False
                self.blocked = 0
            except Exception as e:
                r = 0
                self.errs += 1
                if re.search(r"\b(403|429|52\d)\b", str(e)):                # 期交所擋掉（太頻繁 or 這個 IP）：不要再一直敲，先冷卻，越擋越久
                    self.blocked += 1
                else:
                    self.blocked = 0
                if self.err_since is None:
                    self.err_since = time.time()
                print("掃蕩監控錯誤：", repr(e)[:160], flush=True)
                # 連續抓不到「超過 FUT_ERR_ALERT_SEC 秒」才通知（以前用次數，輪詢改 2 秒後 20 次只要 40 秒就會響）
                if not self.err_told and time.time() - self.err_since >= _cfg("FUT_ERR_ALERT_SEC", 180):
                    self.err_told = True
                    try:
                        why = type(e).__name__
                        txt = str(e)
                        m_ = re.search(r"\b([45]\d\d)\b", txt)
                        if m_:
                            why = f"HTTP {m_.group(1)}"
                        elif "Connection" in txt or "Remote" in txt:
                            why = "連線被中斷"
                        self.send(["⚠️ 期貨報價連續抓不到", f"已 {int(time.time() - self.err_since)} 秒", f"原因 {why[:24]}", "掃蕩提醒可能失效"])
                    except Exception:
                        pass
            self._digest_check()
            if self.blocked:
                time.sleep(min(_cfg("FUT_BLOCK_MAX_SEC", 300), _cfg("FUT_BLOCK_SEC", 30) * 2 ** (self.blocked - 1)))     # 被擋：30、60、120、240、300 秒…
                continue
            time.sleep(min(10, 2 * self.errs + _cfg("FUT_SWEEP_POLL", 5)) if self.errs else (_cfg("FUT_SWEEP_POLL", 5) if r != -1 else 30))   # 抓不到時越等越久，不要一直敲期交所


RUNNER = None


def journal_lines():
    """「期貨→掃蕩紀錄」：機器人在跑就用它記憶體裡的，不然讀存檔"""
    j = RUNNER.eng.journal if (RUNNER is not None and RUNNER.eng.journal) else Journal()
    return j.lines()


def status_lines():
    """「期貨→行情」：現價、今盤高低、各個關鍵價位"""
    if RUNNER is None:
        return ["掃蕩提醒還沒啟動"]
    now = datetime.now(TZ)
    return [f"📍 台指期行情 {now:%H:%M}"] + (RUNNER.level_lines(now) or ["還沒有價位資料"])


def async_sender(send):
    """傳 Telegram 改在背景排隊送（照順序），抓報價不會因為在傳訊息而停下來"""
    import queue
    qu = queue.Queue()

    def worker():
        while True:
            lines, kb = qu.get()
            try:
                send(lines, kb) if kb else send(lines)
            except Exception as e:
                print("掃蕩提醒傳送失敗：", repr(e)[:100], flush=True)
    threading.Thread(target=worker, daemon=True).start()
    return lambda lines, kb=None: qu.put((lines, kb))


def loop(send):
    """send(lines)：把一組短行做成字卡私訊管理者"""
    global RUNNER
    RUNNER = Runner(async_sender(send))
    RUNNER.run()
