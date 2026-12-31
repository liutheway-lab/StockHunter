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
import base64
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
            if s.get("maxbars"):
                r["maxbars"] = s["maxbars"]                    # ICT 單追蹤得比較久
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
            if (r.get("sf") and r.get("sn")) or r["bars"] >= r.get("maxbars", nbars):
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
        pat = [r for r in rows if r.get("tier") in ("滯漲", "轉折", "破", "箱型", "二攻", "ICT")]
        rows = [r for r in rows if r.get("tier") not in ("滯漲", "轉折", "破", "箱型", "二攻", "ICT")]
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
        for tier, title, dr in (("ICT", "ICT 做空", "short"), ("ICT", "ICT 做多", "long"),
                                ("滯漲", "放量滯漲／不跌", None), ("轉折", "結構轉換", None),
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


# ───────────── ICT／SMC 判斷（2026-12-16 起：期貨掃描只用這一套，舊的掃蕩／型態／影線整套已刪除）─────────────
# 做法：60 分K 決定方向（結構向上＝只做多、向下＝只做空），5 分K 找進場：
#   ① 流動性掃蕩：價格刺破前面的 5 分轉折低（高）、或上個交易日／今日全天／開盤30分的低（高）
#   ② MSS／CHoCH：掃完之後，5 分K 收盤站上（跌破）掃蕩前最近的一個短線高（低）＝結構轉變
#   ③ 位移留下 FVG（公允價值缺口）；訂單塊（Order Block）＝推動前最後一根反向 K 棒，當作加分的重疊區
#   ④ 價格回到 FVG 的邊緣（預設上緣）＝進場；出場價放掃蕩極點外面，目標價＝前面還沒走到的波段低（做空）／波段高（做多）；不用固定倍數
# 三樣（掃蕩＋MSS＋FVG）到齊、而且價格回到進場價的那一刻才發一則；之後只再報「出場價到了」或「目標到了」
def _sidx(bar):
    """這根 5 分K 是這個盤的第幾分鐘（日盤從 08:45、夜盤從 15:00 起算）"""
    t = int(bar["t"])
    m = t // 100 * 60 + t % 100
    if bar["sess"] == "0":
        return m - (8 * 60 + 45)
    return m - 15 * 60 if t >= 1500 else m + 24 * 60 - 15 * 60


def _frac(bars, i, n, hi):
    """第 i 根是不是轉折高（低）：比左邊 n 根都高（低）、比右邊 n 根都不低（不高）"""
    b, left, right = bars[i], bars[i - n:i], bars[i + 1:i + 1 + n]
    if len(left) < n or len(right) < n:
        return False
    if hi:
        return b["h"] > max(x["h"] for x in left) and b["h"] >= max(x["h"] for x in right)
    return b["l"] < min(x["l"] for x in left) and b["l"] <= min(x["l"] for x in right)


# ───────────── 5分K 存檔（重啟後接回來）─────────────
BARS_NAME, BARS_BRANCH = "bars_5m.json", "bot-data"       # 存到獨立分支，不動 main（不影響網頁版與排程）
BARS_KEEP = 2400
_BAR_F = ("day", "sess", "t", "o", "h", "l", "c", "v")


def bar_key(b):
    return (b["day"], b["sess"], b["t"])


def bar_order(b):
    """時間順序：同一個交易日夜盤在前、日盤在後；夜盤過午夜的排在後面"""
    night = b["sess"] == "1"
    return (b["day"], 0 if night else 1, b["t"] + 2400 if night and b["t"] < 1500 else b["t"])


def union_bars(old, new, official=()):
    """合併兩份 5分K。同一根：開盤用舊的、收盤用新的、高低取兩邊極值（重啟後第一根是半根，這樣才接得起來）。
    official＝期交所逐筆檔組出來的，有的話一律以它為準"""
    out = {bar_key(b): dict(b) for b in old}
    for b in new:
        a = out.get(bar_key(b))
        if a is None:
            out[bar_key(b)] = dict(b)
        else:
            out[bar_key(b)] = dict(b, o=a["o"], h=max(a["h"], b["h"]), l=min(a["l"], b["l"]),
                                   v=max(a.get("v") or 0, b.get("v") or 0) or None)
    for b in official:
        out[bar_key(b)] = dict(b)
    return sorted(out.values(), key=bar_order)


def find_gaps(bars, official=frozenset()):
    """回傳「這一根的前面缺資料」的位置。兩根都來自期交所檔案的不算（那是完整資料，中間沒有就是休市）"""
    def mins(b):
        t = b["t"] + 2400 if b["sess"] == "1" and b["t"] < 1500 else b["t"]
        return t // 100 * 60 + t % 100

    out = []
    for i in range(1, len(bars)):
        a, b = bars[i - 1], bars[i]
        if bar_key(a) in official and bar_key(b) in official:
            continue
        if (a["day"], a["sess"]) == (b["day"], b["sess"]):
            bad = mins(b) - mins(a) > 10
        else:
            end = 28 * 60 + 55 if a["sess"] == "1" else 13 * 60 + 40          # 上一盤最後一根：04:55／13:40
            start = 15 * 60 if b["sess"] == "1" else 8 * 60 + 45
            bad = mins(a) < end - 10 or mins(b) > start + 10 or (a["sess"] == "1" and (b["day"], b["sess"]) != (a["day"], "0"))
        if bad:
            out.append(i)
    return out


class BarStore:
    """把 5分K 存在 GitHub 的 bot-data 分支。每次存檔都先跟雲端的合併，新舊兩台主機重疊時不會互相蓋掉"""

    def __init__(self):
        self._lock = threading.Lock()
        self._pending, self._branch_ok = None, False

    def _api(self, method, path, **kw):
        return requests.request(method, f"https://api.github.com/repos/{G.GH_REPO}/{path}", timeout=20,
                                headers={"Authorization": f"Bearer {G.GH_TOKEN}", "Accept": "application/vnd.github+json",
                                         "X-GitHub-Api-Version": "2022-11-28"}, **kw)

    def _get(self):
        r = self._api("GET", f"contents/{BARS_NAME}", params={"ref": BARS_BRANCH})
        if r.status_code == 404:
            return [], None
        r.raise_for_status()
        j = r.json()
        rows = json.loads(base64.b64decode(j["content"]).decode("utf-8"))
        return [dict(zip(_BAR_F, x)) for x in rows], j["sha"]

    def load(self):
        return self._get()[0]

    def _ensure_branch(self):
        if self._branch_ok:
            return
        if self._api("GET", f"git/ref/heads/{BARS_BRANCH}").status_code == 404:
            r = self._api("GET", f"git/ref/heads/{G.GH_BRANCH}")
            r.raise_for_status()
            r2 = self._api("POST", "git/refs", json={"ref": f"refs/heads/{BARS_BRANCH}", "sha": r.json()["object"]["sha"]})
            if r2.status_code not in (201, 422):                    # 422＝已經有了
                raise RuntimeError(f"建立分支失敗 {r2.status_code}")
        self._branch_ok = True

    def write(self, bars):
        self._ensure_branch()
        remote, sha = self._get()
        rows = [[b.get(k) for k in _BAR_F] for b in union_bars(remote, bars)[-BARS_KEEP:]]
        body = {"message": "更新 5分K", "branch": BARS_BRANCH,
                "content": base64.b64encode(json.dumps(rows, separators=(",", ":")).encode("utf-8")).decode("ascii")}
        if sha:
            body["sha"] = sha
        r = self._api("PUT", f"contents/{BARS_NAME}", json=body)
        if r.status_code not in (200, 201):
            raise RuntimeError(f"5分K 存檔失敗 {r.status_code}")

    def save(self, bars):
        """背景存檔：上一次還沒存完就只留最新的那份"""
        self._pending = [dict(b) for b in bars]

        def go():
            with self._lock:
                data, self._pending = self._pending, None
                if data is None:
                    return
                try:
                    self.write(data)
                except Exception as e:
                    print("5分K 存檔失敗：", repr(e)[:100], flush=True)
        threading.Thread(target=go, daemon=True).start()


class Ict:
    NAME = "ICT"
    HAS_H1 = True                          # 5 分這套底下再掛一套 60 分的

    def _c(self, name, default):
        return _cfg(name, default)

    def __init__(self, eng):
        self.eng = eng
        self.b5 = []                      # 所有已完成的 5分K（跨盤；最舊的會被丟掉，base＝已丟掉幾根）
        self.base = 0
        self.seen = set()
        self.sw5 = {"hi": [], "lo": []}   # 5 分轉折 {idx（絕對編號）, level, t, used}
        self.b60, self.cur60, self.base60 = [], None, 0   # 完成的 60 分K（最舊的會被丟掉，base60＝已丟掉幾根）、組到一半的那一根
        self.sw60 = {"hi": [], "lo": []}  # 60 分轉折 {idx, level, t, broken}
        self.bias, self.bias_lv, self.bias_t = None, None, None
        self.setups = []                  # 進行中：stage = swept（等 MSS＋FVG）／armed（等回到進場價）
        self.live = []                    # 已經發出去的單：盯出場價、目標價
        self.used = set()                 # 已經用掉的流動性（價位類）
        self.charts = []                  # 發出訊號時順便存下來的圖資料，Runner 會取走去畫圖、傳 Telegram
        self.notes = []                   # 收盤時才作廢的預備通知，Runner 會取走傳出去
        self.official = frozenset()       # 哪些 5分K 來自期交所檔案（完整資料）
        self._live = False                # False＝暖機（只記資料，不判斷）
        self._out60 = []                  # 60 分那套剛發出的通知
        self._flips = []                  # 60 分方向翻多／翻空的通知（排在其他通知前面）
        self.flip_told = set()            # 已經預告過「快翻了」的價位
        self.h1 = Ict60(eng, self) if self.HAS_H1 and _cfg("FUT_H1_ON", True) else None

    # ── 資料進來 ──
    def _bar(self, i):
        return self.b5[i - self.base]

    @property
    def n(self):
        return self.base + len(self.b5)

    def ingest(self, bar):
        """記一根完成的 5分K，更新 60 分K、轉折、方向。重複的回 False"""
        key = (bar["day"], bar["sess"], bar["t"])
        if key in self.seen:
            return False
        self.seen.add(key)
        self.b5.append({k: bar[k] for k in ("day", "sess", "t", "o", "h", "l", "c")} | {"v": bar.get("v")})
        if len(self.b5) > 4000:
            cut = 2000
            self.b5, self.base = self.b5[cut:], self.base + cut
            for side in self.sw5.values():
                side[:] = [s for s in side if s["idx"] >= self.base]
            if len(self.seen) > 6000:
                self.seen = {(b["day"], b["sess"], b["t"]) for b in self.b5}
        self._h60(bar)
        n = self._c("FUT_ICT_N", 2)
        i = self.n - 1 - n
        if i - n >= self.base:
            if _frac(self.b5, i - self.base, n, True):
                self.sw5["hi"].append({"idx": i, "level": self._bar(i)["h"], "t": self._bar(i)["t"], "used": False})
            if _frac(self.b5, i - self.base, n, False):
                self.sw5["lo"].append({"idx": i, "level": self._bar(i)["l"], "t": self._bar(i)["t"], "used": False})
        return True

    def _h60(self, bar):
        s = _sidx(bar)
        key = (bar["day"], bar["sess"], s // 60)
        if self.cur60 is not None and self.cur60["key"] != key:
            self._close60()
        c = self.cur60
        if c is None:
            self.cur60 = {"key": key, "t": bar["t"], "o": bar["o"], "h": bar["h"], "l": bar["l"], "c": bar["c"], "v": bar.get("v")}
        else:
            c["h"], c["l"], c["c"] = max(c["h"], bar["h"]), min(c["l"], bar["l"]), bar["c"]
            c["v"] = ((c.get("v") or 0) + (bar.get("v") or 0)) or None
        if s % 60 >= 55:
            self._close60()

    def _close60(self):
        if self.cur60 is None:
            return
        done = self.cur60
        self.b60.append(done)
        self.cur60 = None
        if len(self.b60) > 600:
            self.b60, self.base60 = self.b60[300:], self.base60 + 300
        h, n = self.b60, self._c("FUT_ICT_HTF_N", 1)
        was = self.bias
        k = len(h) - 1                                           # 本地編號；轉折的 idx 用絕對編號（k + base60）
        i = k - n
        if i >= n:
            if _frac(h, i, n, True):
                self.sw60["hi"].append({"idx": i + self.base60, "level": h[i]["h"], "t": h[i]["t"], "broken": False})
            if _frac(h, i, n, False):
                self.sw60["lo"].append({"idx": i + self.base60, "level": h[i]["l"], "t": h[i]["t"], "broken": False})
        age = self._c("FUT_ICT_HTF_AGE", 60)
        for side in self.sw60.values():                          # 太舊的轉折不再當結構
            side[:] = [s for s in side if k + self.base60 - s["idx"] <= age][-12:]
        c, o = h[k]["c"], h[k]["o"]
        up = [s for s in self.sw60["hi"] if not s["broken"] and c > s["level"]]
        dn = [s for s in self.sw60["lo"] if not s["broken"] and c < s["level"]]
        if up and dn:
            up, dn = (up, []) if c >= o else ([], dn)
        for s in up + dn:
            s["broken"] = True
        if up:
            self.bias, self.bias_lv, self.bias_t = "bull", max(s["level"] for s in up), h[k]["t"]
        elif dn:
            self.bias, self.bias_lv, self.bias_t = "bear", min(s["level"] for s in dn), h[k]["t"]
        if self.HAS_H1 and self._live and was and self.bias != was:
            self._flips.append(self._flip_card(done["c"]))
        self._on60(done)

    # ── 多空轉換提醒 ──
    def _flip_card(self, price):
        bull = self.bias == "bull"
        L = [f"🔄 60分翻{'多' if bull else '空'}了", f"收盤{'站上' if bull else '跌破'} {f0(self.bias_lv)}",
             f"現價 {f0(price)}", f"之後只找做{'多' if bull else '空'}", f"⚠️ 手上{'空' if bull else '多'}單要注意"]
        against = "short" if bull else "long"
        for v in self.live + (self.h1.live if self.h1 is not None else []):
            if v["dir"] == against:
                L += ["", f"之前發的{'空' if bull else '多'}單", f"　進場 {f0(v['entry'])}", f"　出場價 {f0(v['stop'])}"]
        return L

    def _flip_warn(self, bar):
        """60 分K 還沒收，但 5分K 已經收過會讓方向翻掉的價位：先講一聲（同一個價位只講一次）"""
        if not self.HAS_H1 or not self.bias or not _cfg("FUT_FLIP_WARN", True):
            return []
        bull = self.bias == "bear"                               # 現在偏空 → 要注意的是翻多
        lv = [s["level"] for s in self.sw60["hi" if bull else "lo"] if not s["broken"]
              and ((bar["c"] > s["level"]) if bull else (bar["c"] < s["level"])) and (bull, s["level"]) not in self.flip_told]
        if not lv:
            return []
        self.flip_told.update((bull, v) for v in lv)
        v = max(lv) if bull else min(lv)
        return [[f"⚠️ 可能要翻{'多' if bull else '空'}了", f"5分收盤{'站上' if bull else '跌破'} {f0(v)}", f"現價 {f0(bar['c'])}",
                 f"60分收盤還在{'上' if bull else '下'}面", f"就會翻{'多' if bull else '空'}", f"手上{'空' if bull else '多'}單先小心"]]

    def _on60(self, c):
        """一根 60 分K 完成 → 交給 60 分那套 ICT"""
        if self.h1 is None:
            return
        bar = {"day": c["key"][0], "sess": c["key"][1], "t": c["t"], "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"], "v": c.get("v")}
        if self._live:
            self._out60 += self.h1.on_bar(bar)
        else:
            self.h1.ingest(bar)

    def _drain_h1(self):
        """把 60 分那套的通知和圖併進來，Runner 只要看這一邊"""
        out, self._out60 = self._out60, []
        if self.h1 is not None:
            self.charts += self.h1.charts
            self.h1.charts = []
        return out

    def warm(self, bars):
        """機器人剛啟動：用期交所逐筆檔組出的歷史 5分K 把 60 分K 方向先算好（不發任何提醒）"""
        n0 = 0
        for b in bars:
            if self.ingest(b):
                n0 += 1
        return n0

    def merged(self, extra=(), official=()):
        """把存檔／期交所檔案的 5分K 併進來，整個重算。進行中的設定、已發出的單都保留。沒有變化回傳自己"""
        bars = union_bars(extra, self.b5, official)
        off = self.official | {bar_key(b) for b in official}
        if [[b.get(k) for k in _BAR_F] for b in bars] == [[b.get(k) for k in _BAR_F] for b in self.b5]:
            self.official = off
            return self
        new = Ict(self.eng)
        new.official = off
        new.warm(bars)
        new._carry(self)
        if new.h1 is not None and self.h1 is not None:
            new.h1._carry(self.h1)
        new.charts, new.notes, new._live = self.charts, self.notes, self._live
        new.flip_told = self.flip_told
        if self._live and self.bias and new.bias != self.bias:    # 補資料後算出來方向不一樣，也要講
            new.notes.append(new._flip_card(bars[-1]["c"]))
        return new

    def _carry(self, old):
        """重算之後，把舊的進行中設定、已發出的單、用掉的流動性接過來（編號換成新的）"""
        pos = {bar_key(b): self.base + i for i, b in enumerate(self.b5)}
        mv = lambda i: pos.get(bar_key(old.b5[i - old.base]), self.base) if old.base <= i < old.n else self.base
        self.setups = []
        for st in old.setups:
            st = dict(st)
            for k in ("sweep_idx", "ext_idx", "armed_idx", "mss_idx", "fvg_idx", "pool_idx"):
                if st.get(k) is not None:
                    st[k] = mv(st[k])
            if st.get("ob"):
                st["ob"] = (st["ob"][0], st["ob"][1], mv(st["ob"][2]))
            self.setups.append(st)
        for side, lst in old.sw5.items():                        # 已經掃過的轉折維持「用掉了」
            used = {mv(x["idx"]) for x in lst if x["used"]}
            for x in self.sw5[side]:
                x["used"] = x["idx"] in used
        self.used, self.live = old.used, old.live

    def gap_since(self, idx):
        """從第 idx 根到現在，中間有沒有缺資料"""
        i0 = max(idx - self.base, 0)
        return bool(find_gaps(self.b5[i0:], self.official))

    def _from(self, s):
        return min(s.get("pool_idx", s["sweep_idx"]), s["ext_idx"] - 20)

    def end_session(self):
        """一個盤結束：把組到一半的 60 分K 收掉；進行中的設定、還在盯的單都作廢（下一個盤重新來）"""
        self._live = True
        self._close60()
        flips, self._flips = self._flips, []
        self.notes += flips + self._drain_h1()
        self.notes += [self._cancel_card(s, "本盤收盤了") for s in self.setups if s.get("told")]
        self.setups, self.live = [], []

    # ── 找流動性 ──
    def _pools(self, d, i):
        """可以被掃的流動性：d＝long 時是「低」（賣方流動性），short 時是「高」。回傳 [{level, label, t, sw／key}]"""
        age = self._c("FUT_ICT_POOL_AGE", 96)
        side = "lo" if d == "long" else "hi"
        out = [{"level": s["level"], "label": "5分波段" + ("低" if d == "long" else "高"), "t": s["t"], "sw": s}
               for s in self.sw5[side] if not s["used"] and i - s["idx"] <= age and i - s["idx"] >= 1]
        eng = self.eng
        sk = eng.skey or (None, None)
        for name in (("prev_lo", "td_lo", "or_lo") if d == "long" else ("prev_hi", "td_hi", "or_hi")):
            lv = eng.levels.get(name)
            key = (sk[0], sk[1], name, lv)
            if lv is None or key in self.used:
                continue
            out.append({"level": lv, "label": NAMES[name], "t": eng.level_t.get(name), "key": key})
        return out

    def _pivot_ref(self, d, ext_idx):
        """MSS 要突破的短線高（空單＝低）：掃蕩極點之前最近的一個 1 根轉折；找不到就用前 FUT_ICT_LOOK 根的最高（最低）"""
        look = self._c("FUT_ICT_LOOK", 12)
        lo_i = max(self.base, ext_idx - look)
        hi_ = d == "long"
        for j in range(ext_idx - 1, lo_i, -1):
            b, p, nx = self._bar(j), self._bar(j - 1), self._bar(min(j + 1, ext_idx))
            if hi_ and b["h"] > p["h"] and b["h"] >= nx["h"]:
                return b["h"], b["t"]
            if (not hi_) and b["l"] < p["l"] and b["l"] <= nx["l"]:
                return b["l"], b["t"]
        seg = [self._bar(j) for j in range(lo_i, ext_idx)]
        if not seg:
            return None, None
        if hi_:
            m = max(seg, key=lambda b: b["h"])
            return m["h"], m["t"]
        m = min(seg, key=lambda b: b["l"])
        return m["l"], m["t"]

    def _gap(self, d, ext_idx, now_idx):
        """從掃蕩極點那根開始到現在，第一個 FVG：做多＝第 3 根的最低 > 第 1 根的最高。回傳 (下緣, 上緣, 第3根編號)"""
        mn = self._c("FUT_ICT_FVG_MIN", 10)
        for k in range(max(ext_idx + 1, self.base + 2), now_idx + 1):
            if k - 2 < ext_idx - 1:
                continue
            a, c = self._bar(k - 2), self._bar(k)
            if d == "long" and c["l"] - a["h"] >= mn:
                return a["h"], c["l"], k
            if d == "short" and a["l"] - c["h"] >= mn:
                return c["h"], a["l"], k
        return None

    def _ob(self, d, ext_idx, k):
        """訂單塊：FVG 中間那根（推動）之前，最後一根反向 K 棒（做多＝收黑、做空＝收紅）。回傳 (低, 高) 或 None"""
        for j in range(k - 2, max(self.base, ext_idx - 3) - 1, -1):
            b = self._bar(j)
            if (d == "long" and b["c"] < b["o"]) or (d == "short" and b["c"] > b["o"]):
                return b["l"], b["h"], j
        return None

    # ── 每根 5分K ──
    def on_bar(self, bar):
        out = []
        self._live = True
        if not self.ingest(bar):
            return out
        i = self.n - 1
        out += self._track_live(bar)
        self._detect(bar, i)
        out += self._advance(bar, i)
        if self.h1 is not None:
            out += self.h1._track_live(bar)                      # 60 分單的出場價／目標價用 5分K 盯，不用等整點
        out += self._drain_h1()
        flips, self._flips = self._flips, []
        return flips + self._flip_warn(bar) + out

    def _need_bias(self, d):
        if not self._c("FUT_ICT_HTF_STRICT", True):
            return True
        return self.bias == ("bull" if d == "long" else "bear")

    def _detect(self, bar, i):
        sw = self._c("FUT_ICT_SWEEP_MIN", 10)
        for d in ("long", "short"):
            if not self._need_bias(d) or any(s["dir"] == d for s in self.setups):
                continue
            hit = [p for p in self._pools(d, i) if ((bar["l"] <= p["level"] - sw) if d == "long" else (bar["h"] >= p["level"] + sw))]
            if not hit:
                continue
            for p in hit:                                         # 被刺破的流動性：不管後面有沒有成，都算用掉了
                if "sw" in p:
                    p["sw"]["used"] = True
                else:
                    self.used.add(p["key"])
            p = min(hit, key=lambda x: x["level"]) if d == "long" else max(hit, key=lambda x: x["level"])
            ext = bar["l"] if d == "long" else bar["h"]
            ref, ref_t = self._pivot_ref(d, i)
            if ref is None:
                continue
            pool_idx = p["sw"]["idx"] if "sw" in p else max(i - 20, self.base)
            self.setups.append({"dir": d, "pool_idx": pool_idx, "stage": "swept", "pool": p["level"], "label": p["label"], "pool_t": p["t"],
                                "sweep_idx": i, "ext": ext, "ext_t": bar["t"], "ext_idx": i, "ref": ref, "ref_t": ref_t, "mss_idx": None})

    def _advance(self, bar, i):
        out = []
        keep = []
        for s in self.setups:
            d = s["dir"]
            long = d == "long"
            if not self._need_bias(d):
                if s.get("told"):
                    out.append(self._cancel_card(s, "60分方向變了"))
                continue                                         # 60 分方向翻了：作廢
            if s["stage"] == "swept":
                if i - s["sweep_idx"] > self._c("FUT_ICT_MSS_BARS", 12):
                    continue
                if i > s["ext_idx"] and ((bar["l"] < s["ext"]) if long else (bar["h"] > s["ext"])):
                    s["ext"], s["ext_t"], s["ext_idx"] = (bar["l"] if long else bar["h"]), bar["t"], i       # 又創新低（高）：結構重來
                    s["ref"], s["ref_t"] = self._pivot_ref(d, i)
                    s["mss_idx"] = None
                    if s["ref"] is None:
                        continue
                if s["mss_idx"] is None and ((bar["c"] > s["ref"]) if long else (bar["c"] < s["ref"])):
                    s["mss_idx"], s["mss_t"] = i, bar["t"]
                if s["mss_idx"] is not None:
                    g = self._gap(d, s["ext_idx"], i)
                    if g is None:
                        if i - s["mss_idx"] > self._c("FUT_ICT_FVG_WAIT", 3):
                            continue                              # 站回去了但沒有位移缺口：力道不夠，不做
                    else:
                        if not self._arm(s, g, i):
                            continue
                        s["armed_t"] = bar["t"]
                        if self._c("FUT_ICT_PREP", True):
                            s["told"] = True
                            out.append(self._prep(s, bar))
                keep.append(s)
                continue
            # armed：等價格回到進場價
            if i - s["armed_idx"] > self._c("FUT_ICT_ENTRY_BARS", 24):
                if s.get("told"):
                    out.append(self._cancel_card(s, "太久沒回到進場價"))
                continue
            if i == s["armed_idx"]:
                keep.append(s)
                continue
            dead = (bar["l"] <= s["stop"]) if long else (bar["h"] >= s["stop"])
            ran = s["target"] is not None and ((bar["h"] >= s["target"]) if long else (bar["l"] <= s["target"]))
            if dead or ran:
                if s.get("told"):
                    out.append(self._cancel_card(s, "價格越過出場價" if dead else "沒回測就到目標價"))
                continue
            if (bar["l"] <= s["entry"]) if long else (bar["h"] >= s["entry"]):
                out.append(self._fire(s, f"{_hm(bar['t'])}", bar))
                continue
            keep.append(s)
        self.setups = keep
        return out

    def _arm(self, s, g, i):
        d = s["dir"]
        long = d == "long"
        lo, hi, k = g
        buf = self._c("FUT_ICT_STOP_BUF", 5)
        entry = (hi if long else lo) if self._c("FUT_ICT_ENTRY", "top") == "top" else (lo + hi) / 2
        stop = s["ext"] - buf if long else s["ext"] + buf
        ob0 = self._ob(d, s["ext_idx"], k)
        if self._c("FUT_ICT_STOP", "sweep") == "ob" and ob0:      # 停損改放 OB 外面（比掃蕩外面近）；沒有 OB 就維持掃蕩外面
            ob_stop = ob0[0] - buf if long else ob0[1] + buf
            if (ob_stop < entry) if long else (ob_stop > entry):
                stop = max(ob_stop, stop) if long else min(ob_stop, stop)
        risk = abs(entry - stop)
        far = None                                               # 風險超過上限：照樣通知，另外給一個比較近的出場價讓使用者自己判斷
        wide = risk > self._c("FUT_ICT_RISK_MAX", 200)
        if wide:
            c1 = self._bar(k - 2)                                # 近的出場價＝FVG 第一根的最低（做空＝最高）外面
            near = c1["l"] - buf if long else c1["h"] + buf
            if ((stop < near < entry) if long else (entry < near < stop)) and abs(entry - near) >= self._c("FUT_ICT_RISK_MIN", 15):
                far, stop, risk = (stop, risk), near, abs(entry - near)
        if risk < self._c("FUT_ICT_RISK_MIN", 15):
            return False
        for j in range(k + 1, i + 1):                            # FVG 成形之後、站回去之前，價格已經回到進場價過了：這次回測已經過去，不追
            b = self._bar(j)
            if (b["l"] <= entry) if long else (b["h"] >= entry):
                return False
        ob = self._ob(d, s["ext_idx"], k)
        target, rr, tsrc, tnear = self._target(long, entry, risk, i)
        s.update(stage="armed", armed_idx=i, fvg=(lo, hi), fvg_idx=k - 2, entry=entry, stop=stop, risk=risk, ob=ob,
                 target=target, rr=rr, tsrc=tsrc, tnear=tnear, wide=wide, far=far)
        return True

    def _swing_target(self, long, entry, need, i):
        """往回找「還沒被走到的波段高低點」當目標：做空＝前面的波段低、做多＝前面的波段高（停損聚集的地方）。
        波段點＝左右各 FUT_ICT_TARGET_N 根都沒有比它更高／低；之後被碰過的不算。
        回傳 (夠遠的最近一個, 途中太近的那一個)，每個是 (價位, K棒) 或 None"""
        n = self._c("FUT_ICT_TARGET_N", 3)
        key = "h" if long else "l"
        more = (lambda a, b: a > b) if long else (lambda a, b: a < b)
        seen, near = None, None                                   # seen＝j 之後走到過最遠的價
        for j in range(i, self.base - 1, -1):
            b = self._bar(j)
            v = b[key]
            fresh = seen is None or more(v, seen)
            if fresh:
                seen = v
            if not fresh or j - n < self.base or j + n > i:
                continue
            if any(more(self._bar(k)[key], v) for k in range(j - n, j + n + 1)):
                continue
            gain = v - entry if long else entry - v
            if gain <= 0:
                continue
            if gain >= need:
                return (v, b), near
            near = near or (v, b)
        return None, near

    def _extreme(self, long, i):
        """找不到波段點時的備案：本盤到目前的最高（做多）／最低（做空）"""
        b = self._bar(i)
        key, j = (b["day"], b["sess"]), i
        best = b["h"] if long else b["l"]
        while j > self.base:
            p = self._bar(j - 1)
            if (p["day"], p["sess"]) != key:
                break
            best = max(best, p["h"]) if long else min(best, p["l"])
            j -= 1
        return best, "本盤最高" if long else "本盤最低"

    def _target(self, long, entry, risk, i):
        """回傳 (目標價, 幾R, 說明, 途中的大量價位)。沒有合理的點就回 None，不硬湊倍數"""
        need = risk * self._c("FUT_ICT_TARGET_MIN_R", 1.0)          # 太近（賺的比賠的少）的先跳過
        hit, near = self._swing_target(long, entry, need, i)
        word = "高" if long else "低"
        if hit:
            level, b = hit
            where = f"{b['day'][5:].replace('-', '/')}{'日盤' if b['sess'] == '0' else '夜盤'}"
            src = f"{where} {_hm(b['t'])} 波段{word}"
        else:
            level, src = self._extreme(long, i)
            if (level - entry if long else entry - level) < need:
                level = src = None
        rr = None if level is None else round(abs(level - entry) / risk, 1)
        return level, rr, src, (near[0] if near else None)

    def _target_lines(self, s):
        word = "高" if s["dir"] == "long" else "低"
        if s.get("target") is None:
            L = ["目標價 沒有參考點", "　看盤自己決定"]
        else:
            L = [f"目標價 {f0(s['target'])}（1:{s['rr']:g}）", f"　{s['tsrc']}"]
        if s.get("tnear") is not None:
            L.append(f"　途中波段{word} {f0(s['tnear'])}")
        return L

    def on_tick(self, price, now):
        """每次抓到報價（約 5 秒）：看有沒有哪個設定的價格回到進場價（不用等 5分K 收盤，慢 5 分鐘就沒用了）"""
        out = []
        if price is None:
            return out
        keep = []
        for s in self.setups:
            if s["stage"] != "armed":
                keep.append(s)
                continue
            long = s["dir"] == "long"
            if (price <= s["stop"]) if long else (price >= s["stop"]):
                if s.get("told"):
                    out.append(self._cancel_card(s, "價格越過出場價"))
                continue
            if (price <= s["entry"]) if long else (price >= s["entry"]):
                bar = {"day": (self.eng.skey or ("", ""))[0], "sess": (self.eng.skey or ("", ""))[1],
                       "t": now.hour * 100 + now.minute // 5 * 5}
                out.append(self._fire(s, f"{now:%H:%M}", bar))
                continue
            keep.append(s)
        self.setups = keep
        if self.h1 is not None:
            out += self.h1.on_tick(price, now)
            out += self._drain_h1()
        return out

    # ── 預備／取消 ──
    def _prep(self, s, bar):
        """掃蕩＋MSS＋FVG 都到齊、還沒回到進場價：先通知，讓你有時間看圖"""
        long = s["dir"] == "long"
        L = [f"👀 {self.NAME} 預備（做{'多' if long else '空'}）",
             "還沒進場 等價格回來",
             *self._context_lines(s),
             *(["⚠️ 資料有缺口 請對圖"] if self.gap_since(self._from(s)) else []),
             f"掃 {s['label']} {f0(s['pool'])}",
             f"MSS {'站上' if long else '跌破'} {f0(s['ref'])}",
             f"FVG {f0(s['fvg'][0])}～{f0(s['fvg'][1])}"]
        if s.get("ob"):
            L.append(f"OB {f0(s['ob'][0])}～{f0(s['ob'][1])}")
        L += [f"進場 {f0(s['entry'])}",
              f"出場價 {f0(s['stop'])} {'下' if long else '上'}",
              *self._wide_lines(s),
              *self._target_lines(s),
              f"風險 {s['risk']:.0f} 點"]
        self._chart(s, _hm(bar["t"]), "預備", "SETUP")
        self._chart60(s, _hm(bar["t"]))
        return L

    def _wide_lines(self, s):
        """風險超過上限的提醒。有近的出場價時，把原本掃蕩外面那個也列出來"""
        if not s.get("wide"):
            return []
        if not s.get("far"):
            return ["⚠️ 風險偏大 自己判斷"]
        far, risk = s["far"]
        return [f"　掃蕩外 {far:,.0f}（{risk:.0f}點）", f"⚠️ 掃蕩外超過{self._c('RISK_MAX', 200):g}點", "　出場價改列近的", "　要不要進場自己判斷"]

    def _cancel_card(self, s, why):
        return [f"✖ {self.NAME} 預備取消", f"做{'多' if s['dir'] == 'long' else '空'} 進場 {f0(s['entry'])}", why]

    def _prev_first(self, s, w0, most=300):
        """目標的前高／前低那一根如果在圖外，把起點往左移到看得到它"""
        v = s.get("target")
        if v is None:
            return w0
        key = "h" if v > s["entry"] else "l"                   # 目標在進場價上面＝做多
        for j in range(self.n - 2, max(self.base, self.n - most) - 1, -1):
            if abs(self._bar(j)[key] - v) < 0.5:
                return max(self.base, min(w0, j - 6))
        return w0

    def _chart(self, s, when, name, tag):
        if not self._c("FUT_ICT_CHART", True):
            return
        long = s["dir"] == "long"
        first = self.n - 1                                       # 這個盤的第一根：整段開盤時間都畫出來
        while first > self.base and (self._bar(first - 1)["day"], self._bar(first - 1)["sess"]) == (self._bar(first)["day"], self._bar(first)["sess"]):
            first -= 1
        w0 = max(self.base, min(first, s["ext_idx"] - self._c("FUT_ICT_CHART_PRE", 20)))   # 剛開盤時至少往前帶掃蕩前 20 根
        w0 = self._prev_first(s, w0)
        self.charts.append({"setup": dict(s, when=when), "start": w0, "bars": [dict(b) for b in self.b5[w0 - self.base:]],
                            "day": self.b5[-1]["day"], "tag": tag, "gaps": find_gaps(self.b5[w0 - self.base:], self.official),
                            "title": f"ICT {name} {'做多' if long else '做空'}　{self.b5[-1]['day']} {when}"})
        del self.charts[:-3]

    # ── 發單、盯單 ──
    def _fire(self, s, when, bar):
        d = s["dir"]
        long = d == "long"
        liq = self._liquidity(long, s["entry"])
        tag = "結構向上" if long else "結構向下"
        L = [f"{'🔺' if long else '🔻'} {self.NAME} {'做多' if long else '做空'}訊號",
             *self._context_lines(s),
             *(["⚠️ 資料有缺口 請對圖"] if self.gap_since(self._from(s)) else []),
             f"掃 {s['label']} {f0(s['pool'])}"]
        L.append(f"　{'最低' if long else '最高'}到 {_at(s['ext'], s['ext_t'])}")
        L += [f"MSS {'站上' if long else '跌破'} {f0(s['ref'])}", f"　確認 {_hm(s['mss_t'])}",
              f"FVG {f0(s['fvg'][0])}～{f0(s['fvg'][1])}"]
        if s.get("ob"):
            L.append(f"OB {f0(s['ob'][0])}～{f0(s['ob'][1])}")
            if s["ob"][0] <= s["fvg"][1] and s["ob"][1] >= s["fvg"][0]:
                L.append("　與 FVG 重疊")
        L += [f"進場 {f0(s['entry'])}@{when}",
              f"出場價 {f0(s['stop'])} {'下' if long else '上'}",
              *self._wide_lines(s),
              *self._target_lines(s),
              f"風險 {s['risk']:.0f} 點"]
        if liq:
            L.append(f"{'上方高點' if long else '下方低點'} {_at(liq[0], liq[1])}")
        j = self._journal()
        item = {"dir": "long" if long else "short", "name": f"ict_{bar['t']}", "level": s["pool"], "ext": s["stop"], "n": 0, "tier": "ICT",
                "t": bar["t"], "lt": s["pool_t"], "ext_t": s["ext_t"], "trend": "順勢", "maxbars": self._c("FUT_ICT_LOG_BARS", 48)}
        if j:
            fake = dict(bar, c=s["entry"])
            j.opened(item, fake, None)
            j.confirmed(item, fake)
        self._chart(s, when, "訊號", "")
        self._chart60(s, when)
        self.live.append({"dir": d, "entry": s["entry"], "stop": s["stop"], "target": s["target"], "rr": s["rr"], "age": 0})
        return L

    def _journal(self):
        return self.eng.journal

    def _context_lines(self, s):
        """60 分方向的依據，和進場價有沒有落在 60 分的缺口／訂單塊裡"""
        long = s["dir"] == "long"
        L = [f"60分{'偏多' if long else '偏空'} 結構向{'上' if long else '下'}"]
        if self.bias_lv is not None:
            L.append(f"　{'站上' if long else '跌破'} {_at(self.bias_lv, self.bias_t)}")
        if self.h1 is None or len(self.h1.b5) < 20:
            return L + ["　60分K還不夠 無法比對"]
        e = s["entry"]
        zones = self.h1.zones(s["dir"])
        hit = [z for z in zones if z["lo"] <= e <= z["hi"]]
        if hit:
            L += ["✅ 進場在 60分 FVG 裡", f"　{f0(hit[0]['lo'])}～{f0(hit[0]['hi'])}"]
        elif any(z["ob"] and z["ob"][0] <= e <= z["ob"][1] for z in zones):
            ob = next(z["ob"] for z in zones if z["ob"] and z["ob"][0] <= e <= z["ob"][1])
            L += ["✅ 進場在 60分 OB 裡", f"　{f0(ob[0])}～{f0(ob[1])}"]
        else:
            L.append("進場不在 60分 FVG／OB")
        return L

    def _chart60(self, s, when):
        """5 分訊號多附一張 60 分K 圖：缺口、訂單塊，加上這次的進場／出場價／目標價"""
        if not _cfg("FUT_ICT_CHART", True) or self.h1 is None or len(self.h1.b5) < 20:
            return
        h = self.h1
        w0 = max(0, len(h.b5) - _cfg("FUT_H1_CHART_BARS", 70))
        long = s["dir"] == "long"
        e = s["entry"]
        zones = sorted(h.zones(s["dir"]), key=lambda z: abs((z["lo"] + z["hi"]) / 2 - e))[:3]
        self.charts.append({"ctx": True, "tf": 60, "setup": dict(s, when=when), "start": h.base + w0, "bars": [dict(b) for b in h.b5[w0:]],
                            "zones": zones, "day": self.b5[-1]["day"], "tag": "", "gaps": [],
                            "title": f"60分K 參考圖（{'做多' if long else '做空'}）　{self.b5[-1]['day']} {when}"})

    def _liquidity(self, long, entry):
        """進場價另一側最近、還沒被掃的 60 分轉折（做多＝上方的高、做空＝下方的低），給你看目標會碰到什麼"""
        side = self.sw60["hi" if long else "lo"]
        c = [s for s in side if not s["broken"] and ((s["level"] > entry) if long else (s["level"] < entry))]
        if not c:
            return None
        s = min(c, key=lambda x: abs(x["level"] - entry))
        return s["level"], s["t"]

    def _head(self, icon, long, what):
        one = f"{icon} {self.NAME} {'做多' if long else '做空'} {what}"
        return [one] if cells(one) <= 24 else [f"{icon} {self.NAME} {what}", "做多單" if long else "做空單"]

    def _track_live(self, bar):
        out, keep = [], []
        for v in self.live:
            long = v["dir"] == "long"
            v["age"] += 1
            if (bar["l"] <= v["stop"]) if long else (bar["h"] >= v["stop"]):
                out.append([*self._head("❌", long, "出場價到了"), f"進場 {f0(v['entry'])}", f"出場價 {f0(v['stop'])}", "這單虧 1R"])
            elif v["target"] is not None and ((bar["h"] >= v["target"]) if long else (bar["l"] <= v["target"])):
                out.append([*self._head("🎯", long, "目標價到了"), f"進場 {f0(v['entry'])}", f"目標價 {f0(v['target'])}", f"這單賺 {v['rr']:g}R"])
            elif v["age"] < self._c("FUT_ICT_LOG_BARS", 48):
                keep.append(v)
        self.live = keep
        return out

    def status(self):
        """給「期貨→行情」：60 分方向、進行中的設定"""
        L = []
        if self.bias:
            L.append(f"60分{'偏多' if self.bias == 'bull' else '偏空'}")
            if self.bias_lv is not None:
                L.append(f"　{'站上' if self.bias == 'bull' else '跌破'} {_at(self.bias_lv, self.bias_t)}")
        else:
            L.append("60分方向 還不明")
        for s in self.setups:
            long = s["dir"] == "long"
            if s["stage"] == "armed":
                L += [f"等做{'多' if long else '空'}", f"　進場 {f0(s['entry'])}", f"　出場價 {f0(s['stop'])}"]
            else:
                L += [f"{'掃低' if long else '掃高'}後等 MSS", f"　要{'站上' if long else '跌破'} {f0(s['ref'])}"]
        if self.h1 is not None:
            for s in self.h1.setups:
                long = s["dir"] == "long"
                if s["stage"] == "armed":
                    L += [f"60分ICT 等做{'多' if long else '空'}", f"　進場 {f0(s['entry'])}", f"　出場價 {f0(s['stop'])}"]
                else:
                    L += [f"60分ICT {'掃低' if long else '掃高'}後", f"　要{'站上' if long else '跌破'} {f0(s['ref'])}"]
        return L


class Ict60(Ict):
    """同一套 ICT 判斷，但整個看 60 分K：b5 這裡裝的是 60 分K。跨盤有效，收盤不作廢"""
    NAME = "60分ICT"
    HAS_H1 = False
    DEFAULTS = {"N": 2, "POOL_AGE": 60, "MSS_BARS": 8, "ENTRY_BARS": 24, "LOG_BARS": 576,   # LOG_BARS 用 5分K 算（約 48 小時）
                "RISK_MAX": 500, "CHART_PRE": 20}

    def __init__(self, eng, parent):
        super().__init__(eng)
        self.parent = parent

    def _c(self, name, default):
        k = name.replace("FUT_ICT_", "")
        return _cfg("FUT_H1_" + k, self.DEFAULTS.get(k, _cfg(name, default)))

    def _h60(self, bar):                                          # 收到的本來就是 60 分K：直接拿來算方向
        self.cur60 = {"key": (bar["day"], bar["sess"], _sidx(bar) // 60), "t": bar["t"],
                      "o": bar["o"], "h": bar["h"], "l": bar["l"], "c": bar["c"], "v": bar.get("v")}
        self._close60()

    def on_bar(self, bar):
        if not self.ingest(bar):
            return []
        i = self.n - 1
        self._detect(bar, i)
        return self._advance(bar, i)

    def _pools(self, d, i):
        """只用 60 分的波段高低；中間已經被走過的不算"""
        age, sw = self._c("FUT_ICT_POOL_AGE", 60), self._c("FUT_ICT_SWEEP_MIN", 10)
        long = d == "long"
        out = []
        for s in self.sw5["lo" if long else "hi"]:
            if s["used"] or not (1 <= i - s["idx"] <= age):
                continue
            seg = (self._bar(j) for j in range(max(s["idx"] + 1, self.base), i))
            if any((b["l"] <= s["level"] - sw) if long else (b["h"] >= s["level"] + sw) for b in seg):
                continue
            out.append({"level": s["level"], "label": "60分波段" + ("低" if long else "高"), "t": s["t"], "sw": s})
        return out

    def _extreme(self, long, i):
        n = self._c("FUT_ICT_TARGET_BARS", 40)
        seg = [self._bar(j) for j in range(max(self.base, i - n + 1), i + 1)]
        return (max(b["h"] for b in seg), "近40根60分高") if long else (min(b["l"] for b in seg), "近40根60分低")

    def zones(self, d):
        """還沒被完全補掉的 60 分 FVG（做多看下方支撐的缺口、做空反過來），每個附上它的 OB"""
        long = d == "long"
        mn = self._c("FUT_ICT_FVG_MIN", 10)
        out = []
        for k in range(max(2, len(self.b5) - 70), len(self.b5)):
            a, c = self.b5[k - 2], self.b5[k]
            lo, hi = (a["h"], c["l"]) if long else (c["h"], a["l"])
            if hi - lo < mn:
                continue
            if any((b["l"] <= lo) if long else (b["h"] >= hi) for b in self.b5[k + 1:]):
                continue
            ob = self._ob(d, self.base + max(k - 8, 0), self.base + k)
            out.append({"lo": lo, "hi": hi, "idx": self.base + k - 2, "ob": (ob[0], ob[1], ob[2]) if ob else None})
        return out

    def gap_since(self, idx):
        """缺資料要看底下的 5分K"""
        start = bar_order(self.b5[max(idx - self.base, 0)])
        p = self.parent
        return any(bar_order(p.b5[g]) > start for g in find_gaps(p.b5, p.official))

    def _context_lines(self, s):
        long = s["dir"] == "long"
        L = ["週期 60分K（持有較久）", f"60分{'偏多' if long else '偏空'} 結構向{'上' if long else '下'}"]
        if self.bias_lv is not None:
            L.append(f"　{'站上' if long else '跌破'} {_at(self.bias_lv, self.bias_t)}")
        return L

    def _chart60(self, s, when):
        pass

    def _journal(self):
        return None                                               # 不混進 5 分的掃蕩統計

    def _chart(self, s, when, name, tag):
        if not _cfg("FUT_ICT_CHART", True):
            return
        long = s["dir"] == "long"
        w0 = max(self.base, min(self.n - _cfg("FUT_H1_CHART_BARS", 70), s["ext_idx"] - 20))
        w0 = self._prev_first(s, w0)
        self.charts.append({"tf": 60, "setup": dict(s, when=when), "start": w0, "bars": [dict(b) for b in self.b5[w0 - self.base:]],
                            "day": self.parent.b5[-1]["day"], "tag": tag, "gaps": [],
                            "title": f"60分ICT {name} {'做多' if long else '做空'}　{self.parent.b5[-1]['day']} {when}"})

    def end_session(self):
        pass


def _need_pillow():
    """Render 的安裝指令漏了 pillow 時的備案：第一次要畫圖才現場裝（約十秒），裝好就一直能用"""
    try:
        import PIL  # noqa: F401
        return
    except ImportError:
        pass
    import subprocess
    import sys
    print("沒有 Pillow，現場安裝…", flush=True)
    r = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "pillow"], capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        print("現場安裝 Pillow 失敗：", (r.stderr or r.stdout)[-200:], flush=True)
    import importlib
    importlib.invalidate_caches()
    import PIL  # noqa: F401  （還是沒有就丟 ImportError，由呼叫端通知）


def ict_png(ch, gutter=0):
    """把一張 ICT 訊號畫成圖（5 分K＋被掃價位＋MSS＋FVG＋OB＋進場／出場價／目標價），回傳 PNG 的 bytes。
    深色看盤樣式：價位標籤放在右側價格軸上，圖框內不放任何字，才不會擋到。
    用 Pillow 畫（很輕、不用裝 matplotlib），文字全部用英文數字：Render 的主機沒有中文字型，中文會變成方框"""
    _need_pillow()
    from PIL import Image, ImageDraw, ImageFont
    s, bars, w0 = ch["setup"] or {}, ch["bars"], ch["start"]
    now = ch.get("now")                                        # 現況圖（期貨→現況圖）：設定走到哪就畫到哪，沒有的就不畫
    long = now["bias"] != "bear" if now else s["dir"] == "long"
    K = 2                                                      # 先畫兩倍大再縮小，線條和字的邊緣才平滑
    def font(px):
        try:
            return ImageFont.load_default(size=px * K)
        except TypeError:                                      # 很舊的 Pillow：只有小字型
            return ImageFont.load_default()
    F_TAG, F_AXIS, F_HEAD, F_SUB = font(22), font(24), font(29), font(25)
    BG, GRID, BORDER = (19, 23, 34), (33, 39, 54), (48, 55, 72)
    TEXT, MUTED = (222, 225, 232), (125, 131, 147)
    UP, DN = (242, 72, 84), (20, 166, 138)                     # 台股習慣：紅漲綠跌
    RED, GREEN, BLUE, SKY = (214, 48, 64), (12, 138, 112), (46, 110, 230), (86, 190, 240)
    ORANGE, PURPLE, GREY = (245, 160, 60), (170, 130, 255), (160, 166, 180)

    e, st, tg = s.get("entry"), s.get("stop"), s.get("target")
    CO = {"STOP": (222, 52, 68), "TARGET": (14, 148, 102), "ENTRY": (236, 238, 244),     # 紅、綠、白
          "FVG": (46, 118, 245), "OB": (232, 128, 24), "SWEEP": (146, 80, 224),          # 藍、橘、紫
          "MSS": (244, 208, 52), "PREV": (232, 84, 166), "WATCH": (232, 84, 166),        # 黃、粉紅（前低／前高＝目標價）、粉紅（要盯的價位）
          "NOW": (98, 106, 124)}
    INK = lambda col: (20, 24, 34) if col in (CO["ENTRY"], CO["MSS"]) else (255, 255, 255)   # 淺底用深色字
    ctx, h1 = bool(ch.get("ctx")), ch.get("tf") == 60          # ctx＝5分訊號附的 60分參考圖
    zones = ch.get("zones") or []
    OB_TAG = (184, 112, 28)
    blo, bhi = s.get("fvg") or (None, None)
    n = len(bars)
    if now:
        COL = {"NOW": (90, 96, 112), "WATCH": (176, 118, 30), "STOP": RED, "TARGET": GREEN, "ENTRY": BLUE,
               "FVG HIGH": BLUE, "FVG LOW": BLUE, "OB HIGH": OB_TAG, "OB LOW": OB_TAG, "SWEEP": (110, 80, 190), "MSS": (110, 80, 190)}
        tags = [(v, COL[name], name) for v, name in now["tags"]]
    else:
        tags = [(st, RED, "STOP"), (s["ext"], (110, 80, 190), "SWEEP"), (bhi, BLUE, "FVG HIGH"), (blo, BLUE, "FVG LOW"), (tg, GREEN, "TARGET")]
        tags.append((e, BLUE, "ENTRY"))
        if ctx:
            tags = [(st, RED, "STOP"), (s["ext"], (110, 80, 190), "SWEEP"), (e, BLUE, "ENTRY"), (tg, GREEN, "TARGET")]
            if zones:                                          # 60分圖跟 5分一樣標出缺口上下緣（最靠近進場價的那個）
                tags += [(zones[0]["hi"], BLUE, "FVG HIGH"), (zones[0]["lo"], BLUE, "FVG LOW")]
        ob = (zones[0]["ob"] if zones else None) if ctx else s.get("ob")
        if ob:                                                 # 訂單塊上下緣也標價
            tags += [(ob[1], OB_TAG, "OB HIGH"), (ob[0], OB_TAG, "OB LOW")]
    if not ctx and s.get("ref") is not None and not any(t[2] == "MSS" for t in tags):
        tags.append((s["ref"], None, "MSS"))
    if tg is not None:                                         # 前低（做空）／前高（做多）＝獲利目標，箭頭指出是哪一根
        tags.append((tg, None, "PREV"))
    tags = [(v, CO[name.split()[0]], name) for v, _, name in tags if v is not None]    # 沒有目標價就不畫
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    AXIS = int(max(probe.textlength(f"{name}  {v:,.0f}", font=F_TAG) for v, _, name in tags) / K) + 40   # 右側價格軸寬度
    # 結構價位（SWEEP／FVG／OB／MSS）放在圖內左邊的空白處，交易價位（進場／出場／目標／現價）放右側價格軸
    struct = [t for t in tags if t[2].startswith(("SWEEP", "FVG", "OB ", "MSS", "PREV"))]
    tags = [t for t in tags if t not in struct]
    merged = []                                                # 一個區域一個標籤：FVG 下緣-上緣
    for zone in ("FVG", "OB"):
        pair = [t for t in struct if t[2].startswith(zone + " ")]
        if pair:
            lo_v, hi_v = min(t[0] for t in pair), max(t[0] for t in pair)
            merged.append(((lo_v + hi_v) / 2, pair[0][1], f"{zone}  {lo_v:,.0f}-{hi_v:,.0f}", zone))
    for k, z in enumerate(zones[1:], 1):                       # 其他畫出來的缺口也各自標價
        merged.append(((z["lo"] + z["hi"]) / 2, CO["FVG"], f"FVG  {z['lo']:,.0f}-{z['hi']:,.0f}", f"FVG{k}"))
    for v, col, name in struct:
        if name == "SWEEP":                                    # 掃過去最遠的地方
            merged.append((v, col, f"SWEEP {'LOW' if long else 'HIGH'}  {v:,.0f}", "SWEEP"))
        elif name == "MSS":
            merged.append((v, col, f"MSS  {v:,.0f}", "MSS"))
        elif name == "PREV":                                   # 目標的前高（做多）／前低（做空）
            merged.append((v, col, f"PREV {'HIGH' if long else 'LOW'}  {v:,.0f}", "PREV"))
    notes = [m for m in merged if m[3] in ("SWEEP", "PREV")]   # 掃蕩點、前高低：不用標籤框，箭頭直接指到那根 K
    struct = [m for m in merged if m not in notes]
    L, T, B, ZONE = 14, 118, 48, 70
    HX = L                                                     # 標題列、圖例的左緣
    H = 820
    W = max(1100, min(n * 9 + L + ZONE + AXIS, 1800)) + gutter   # K 棒越多圖越寬（夜盤整段約 170 根）
    L += gutter                                                # gutter 只有圖內真的找不到空位時才用：加寬圖，K 棒不縮
    PR = W - AXIS                                              # 圖框右緣
    cw = (PR - L - ZONE) / n
    if now:
        vals = [t[0] for t in tags + struct + notes] + [z[k] for z in zones for k in ("lo", "hi")]
    else:
        vals = [t[0] for t in notes] + [v for v in [st, tg, *([blo, bhi] if not ctx else [z[k] for z in zones for k in ("lo", "hi")])] if v is not None]
    lo_ = min(min(b["l"] for b in bars), *vals)
    hi_ = max(max(b["h"] for b in bars), *vals)
    pad = max((hi_ - lo_) * 0.09, 1)
    lo_, hi_ = lo_ - pad, hi_ + pad
    X = lambda i: L + (i + 0.5) * cw
    Y = lambda v: T + (hi_ - v) * (H - T - B) / (hi_ - lo_)
    rel = lambda idx: idx - w0

    img = Image.new("RGBA", (W * K, H * K), BG + (255,))
    d = ImageDraw.Draw(img)
    P = lambda *a: [v * K for v in a]
    def line(x0, y0, x1, y1, col, wd=1):
        d.line(P(x0, y0, x1, y1), fill=col, width=max(int(wd * K), 1))
    def dash(y, x0, x1, col, on=7, off=6, wd=1.5):
        x = x0
        while x < x1:
            line(x, y, min(x + on, x1), y, col, wd)
            x += on + off
    def text(x, y, txt, col, f, bold=False):
        d.text((x * K, y * K), txt, fill=col, font=f, stroke_width=1 if bold else 0, stroke_fill=col)
    tw = lambda txt, f: d.textlength(txt, font=f) / K
    def shade(x0, y0, x1, y1, col, alpha, edge=0):
        ov = Image.new("RGBA", img.size, (0, 0, 0, 0))
        ImageDraw.Draw(ov).rectangle(P(x0, min(y0, y1), x1, max(y0, y1)), fill=col + (alpha,),
                                     outline=col + (edge,) if edge else None, width=2 * K)
        img.alpha_composite(ov)

    step_y = (hi_ - lo_) / 6                                   # 價格格線
    unit = next(u for u in (10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 5000) if u >= step_y or u == 5000)
    grid = [v for v in range(int(lo_ // unit + 1) * unit, int(hi_) + 1, unit)]
    for v in grid:
        line(L, Y(v), PR, Y(v), GRID)
    step, t_end = max(n // 8, 1), -99
    marks = list(range(0, n, step))
    if h1:                                                     # 60分圖跨很多天：標日期（每個交易日第一根）
        marks = [i for i in range(n) if i == 0 or bars[i]["day"] != bars[i - 1]["day"]]
    for i in marks:                                            # 時間刻度
        line(X(i), T, X(i), H - B, GRID)
        hm = bars[i]["day"][5:].replace("-", "/") if h1 else _hm(bars[i]["t"])
        tx = max(X(i) - tw(hm, F_AXIS) / 2, L)
        if tx >= t_end + 16:                                   # 跟前一個時間太擠就不寫
            text(tx, H - B + 10, hm, MUTED, F_AXIS)
            t_end = tx + tw(hm, F_AXIS)

    # 色塊：FVG、OB（到現在這根）、風險／報酬（最後一根右邊）
    end = X(n - 1) + cw / 2
    rx0 = end
    rx1 = rx0 + ZONE
    fx0 = X(max(rel(s["fvg_idx"]), 0)) - cw / 2 if blo is not None and not ctx else 0
    for k, z in enumerate(zones):                              # 參考圖：60分缺口（最靠近進場價的那個再畫它的 OB）
        if k == 0 and z["ob"]:
            shade(max(X(rel(z["ob"][2])) - cw / 2, L), Y(z["ob"][1]), end, Y(z["ob"][0]), CO["OB"], 105, 255)
        shade(max(X(rel(z["idx"])) - cw / 2, L), Y(z["hi"]), end, Y(z["lo"]), CO["FVG"], 105, 255)
    if s.get("ob") and not ctx:
        shade(X(max(rel(s["ob"][2]), 0)) - cw / 2, Y(s["ob"][1]), end, Y(s["ob"][0]), CO["OB"], 105, 255)
    if not ctx and blo is not None:
        shade(fx0, Y(bhi), end, Y(blo), CO["FVG"], 105, 255)
    if e is not None:
        shade(rx0, Y(e), rx1, Y(st), UP, 62)
        if tg is not None:
            shade(rx0, Y(e), rx1, Y(tg), DN, 52)
    d = ImageDraw.Draw(img)
    prev_at = []                                               # 形成前高／前低的那根
    if tg is not None:
        k_ = "h" if long else "l"
        prev_at = [i for i in range(n - 1) if abs(bars[i][k_] - tg) < 0.5]
        if prev_at:
            dash(Y(tg), X(prev_at[-1]), rx0, CO["PREV"], 9, 5, 1.5)
    if not ctx and s.get("ref") is not None and s.get("sweep_idx") is not None:
        dash(Y(s["ref"]), X(max(rel(s["sweep_idx"]) - 10, 0)), rx1, CO["MSS"], 8, 5, 1.5)     # MSS
    # 五個價位的線：色塊內是亮線，往右到價格軸是淡虛線
    for v, col, name in tags:                                  # 只有價格軸上的那些拉線
        if name in ("NOW", "WATCH"):                          # 現價、要盯的價位：整張圖拉一條虛線
            dash(Y(v), L, PR, col, 4 if name == "NOW" else 11, 5, 1.5 if name == "NOW" else 2)
        elif name.startswith(("FVG", "OB")):
            dash(Y(v), end, PR, col, 6, 5)
        else:
            line(rx0, Y(v), rx1, Y(v), col, 2)
            dash(Y(v), rx1, PR, col, 2, 5, 1)

    # 幫結構標籤找空位：不蓋 K 棒、不蓋色塊、彼此不疊；越靠左、越靠近它的價位越好
    blocks = [(X(i) - cw * 0.45, Y(b["h"]) - 3, X(i) + cw * 0.45, Y(b["l"]) + 3) for i, b in enumerate(bars)]
    starts = {}
    for v, col, _, name in struct:
        if name[:3] == "FVG" and name[3:]:
            starts[name] = X(max(rel(zones[int(name[3:])]["idx"]), 0)) - cw / 2
        elif name.startswith("FVG"):
            starts[name] = X(max(rel(zones[0]["idx"] if ctx or blo is None else s["fvg_idx"]), 0)) - cw / 2
        elif name.startswith("OB"):
            ob_ = zones[0]["ob"] if ctx or not s.get("ob") else s["ob"]
            starts[name] = X(max(rel(ob_[2]), 0)) - cw / 2
        elif name == "SWEEP" and not ctx and s.get("ext_idx") is not None:
            starts[name] = X(max(rel(s["ext_idx"]), 0))
        else:
            starts[name] = end
    boxes = []
    if not ctx and blo is not None:
        boxes.append((fx0, Y(bhi), end, Y(blo)))
    if not ctx and s.get("ob"):
        boxes.append((X(max(rel(s["ob"][2]), 0)) - cw / 2, Y(s["ob"][1]), end, Y(s["ob"][0])))
    for k, z in enumerate(zones):
        boxes.append((X(max(rel(z["idx"]), 0)) - cw / 2, Y(z["hi"]), end, Y(z["lo"])))
        if k == 0 and z["ob"]:
            boxes.append((X(max(rel(z["ob"][2]), 0)) - cw / 2, Y(z["ob"][1]), end, Y(z["ob"][0])))
    obstacles = blocks + boxes
    order = sorted(struct, key=lambda t: -t[0])                # 價位高的排上面
    widths = [tw(t[2], F_TAG) + 26 for t in order]
    col_w = max(widths, default=0)                             # 全部同寬、靠左對齊成一直排

    def column(x, avoid):
        out, ymin, cost, far = [], T, 0, 0
        for v, col, label, kind in order:
            busy = [(y0, y1) for x0, y0, x1, y1 in avoid if x0 < x + col_w + 6 and x1 > x - 6]
            free = [y for y in range(ymin, H - B - 33, 4) if not any(y0 < y + 34 and y1 > y - 2 for y0, y1 in busy)]
            if not free:
                return None
            y = min(free, key=lambda yy: abs(yy + 16 - Y(v)))
            out.append(((x, y, x + col_w, y + 32), v, col, label, kind))
            cost += abs(y + 16 - Y(v))
            far = max(far, abs(y + 16 - Y(v)))
            ymin = y + 36
        return cost, far, out

    placed = []
    if order:
        if gutter:
            best = column(8, [])
        else:
            tries = [column(x, obstacles) for x in range(L + 6, max(int(end - col_w), L + 6) + 1, 12) if x + col_w <= end]
            tries = [t for t in tries if t and t[1] <= 170]      # 離自己的價位太遠就不算排得下
            best = min(tries, key=lambda t: t[0] + (t[2][0][0][0] - L) * 0.6 * len(order), default=None)
            if best is None:                                   # 圖內排不下：左邊加寬一欄，K 棒不縮
                return ict_png(ch, gutter=int(col_w) + 30)
        placed = best[2] if best else []
    ch["_layout"] = {"labels": [p[0] for p in placed], "candles": blocks, "cw": cw, "gutter": gutter}
    for (x0, y0, x1, y1), v, col, label, name in placed:       # 引線（畫在 K 棒後面）：標籤 → 它的價位 → 色塊
        dim = tuple((c * 3 + b) // 4 for c, b in zip(col, BG))
        tx = max(starts[name], L)
        if x1 <= tx:
            line(x1, y0 + 16, min(x1 + 10, tx), Y(v), col, 1.5)
            dash(Y(v), min(x1 + 10, tx), tx, dim, 4, 5, 1.2)
        else:
            dash(Y(v), x1, end, dim, 4, 5, 1.2)
            if not y0 <= Y(v) <= y1:
                line((x0 + x1) / 2, y0 if Y(v) < y0 else y1, (x0 + x1) / 2, Y(v), col, 1.2)

    for i, b in enumerate(bars):                               # K 棒
        col = UP if b["c"] >= b["o"] else DN
        line(X(i), Y(b["h"]), X(i), Y(b["l"]), col, 1.2)
        y0, y1 = sorted((Y(b["o"]), Y(b["c"])))
        d.rectangle(P(X(i) - cw * 0.34, y0, X(i) + cw * 0.34, max(y1, y0 + 1)), fill=col)
    for g in ch.get("gaps") or []:                             # 缺資料的地方畫一條直線，才不會看成連續的
        gx = X(g) - cw / 2
        for y in range(T, H - B, 12):
            line(gx, y, gx, min(y + 6, H - B), ORANGE, 2)
        text(gx + 4, H - B - 32, "GAP", ORANGE, F_AXIS)
    up = 1 if long else -1
    line(L, H - B, PR, H - B, BORDER)
    line(PR, T, PR, H - B, BORDER)

    # 右側價格軸：五個價位用實心標籤，其他是一般刻度
    tags.sort(key=lambda t: -t[0])                             # 由上到下；太近的錯開
    ys = []
    for v, _, _ in tags:
        ys.append(max(Y(v) - 16, ys[-1] + 35 if ys else T))
    floor = H - B - 32
    for k in range(len(ys) - 1, -1, -1):
        ys[k] = min(ys[k], floor - 35 * (len(ys) - 1 - k))
    for v in grid:
        if all(abs(Y(v) - (ty + 16)) > 27 for ty in ys):
            text(PR + 18, Y(v) - 14, f"{v:,.0f}", MUTED, F_AXIS)
    for (v, col, name), ty in zip(tags, ys):
        x0, x1 = PR + 8, W - 8
        d.polygon(P(PR, Y(v), x0 + 2, ty + 7, x0 + 2, ty + 25), fill=col)        # 小尖角指到原本的價位
        d.rounded_rectangle(P(x0, ty, x1, ty + 32), radius=6 * K, fill=col)
        text(x0 + 11, ty + 4, name, INK(col), F_TAG)
        num = f"{v:,.0f}"
        text(x1 - 11 - tw(num, F_TAG), ty + 4, num, INK(col), F_TAG, bold=True)

    # SWEEP／PREV：文字找最近的空位（不蓋 K 棒、色塊、其他標籤），畫箭頭指過去
    taken = obstacles + [p[0] for p in placed]
    said = []
    arrows = []
    def hits(x1, y1, x2, y2, rects):                          # 線段有沒有穿過任何一塊
        for k in range(21):
            px, py = x1 + (x2 - x1) * k / 20, y1 + (y2 - y1) * k / 20
            if any(r[0] - 3 <= px <= r[2] + 3 and r[1] - 3 <= py <= r[3] + 3 for r in rects):
                return True
        return False
    def edge(x, y, w_, h_, ax, ay):                           # 箭頭從文字的哪一點出發
        sx = min(max(ax, x + 6), x + w_ - 6)
        sy = y if ay < y else y + h_ if ay > y + h_ else y + h_ / 2
        if sy == y + h_ / 2:
            sx = x if ax < x else x + w_
        return sx, sy
    for v, col, label, kind in notes:
        word = label
        if kind == "PREV":
            hit = prev_at
            if not hit:                                        # 那一根在圖的左邊以外：指向左緣並寫日期
                when_ = str(s.get("tsrc") or "")[:5]
                if len(when_) == 5 and when_[2] == "/":
                    word = f"{label}  ({when_})"
        else:
            key_ = "l" if long else "h"
            hit = [i for i in range(n) if abs(bars[i][key_] - v) < 0.5]
            if s.get("ext_idx") is not None and 0 <= rel(s["ext_idx"]) < n and not ctx:
                hit = [rel(s["ext_idx"])]
            if not hit:                                        # 60分圖上是 5分的價位：指最後一根碰到它的
                hit = [i for i in range(n) if bars[i]["l"] - 0.5 <= v <= bars[i]["h"] + 0.5]
        ax, ay = X(hit[-1]) if hit else L + 2, Y(v)
        w_, h_ = tw(word, F_TAG) + 8, 26
        best = None
        for gap in (6, 2):                                     # 先留寬一點的空隙，真的擠才貼近
            y = T
            while y <= H - B - h_:
                near_ = [(x0, x1) for x0, y0, x1, y1 in taken if y0 < y + h_ + gap and y1 > y - gap]
                x = L + 4
                while x <= end - w_:
                    if not any(x0 < x + w_ + gap and x1 > x - gap for x0, x1 in near_):
                        dx, dy = x + w_ / 2 - ax, y + h_ / 2 - ay
                        low_ = long != (kind == "PREV")        # 這個點是低點嗎（掃蕩點和目標在相反邊）
                        away = dy > 0 if low_ else dy < 0      # 低點寫在下面、高點寫在上面比較直覺
                        cost = abs(dx) * 0.8 + abs(dy) + (0 if away else 25) + (60 if abs(dy) < 20 and abs(dx) < w_ else 0)
                        if best is None or cost < best[0]:
                            sx_, sy_ = edge(x, y, w_, h_, ax, ay)
                            box_ = [(x, y, x + w_, y + h_)]
                            if hits(sx_, sy_, ax, ay, said) or any(hits(*a_, box_) for a_ in arrows):
                                x += 6                        # 箭頭不穿過別的字，字也不壓在別的箭頭上
                                continue
                            best = (cost, x, y)
                    x += 6
                y += 4
            if best:
                break
        if best is None:
            if not gutter:
                return ict_png(ch, gutter=int(w_) + 30)
            best = (0, 8, max(T, min(ay - h_ / 2, H - B - h_)))
        x, y = best[1], best[2]
        rect = (x, y, x + w_, y + h_)
        taken.append(rect)
        said.append(rect)
        # 箭頭：從文字最靠近的邊指到價位
        sx, sy = edge(x, y, w_, h_, ax, ay)
        arrows.append((sx, sy, ax, ay))
        vx, vy = ax - sx, ay - sy
        dist = max((vx * vx + vy * vy) ** 0.5, 1)
        ux, uy = vx / dist, vy / dist
        tipx, tipy = ax - ux * 4, ay - uy * 4
        if dist > 12:
            line(sx, sy, tipx - ux * 6, tipy - uy * 6, col, 2)
        d.polygon(P(tipx, tipy, tipx - ux * 11 - uy * 6, tipy - uy * 11 + ux * 6, tipx - ux * 11 + uy * 6, tipy - uy * 11 - ux * 6), fill=col)
        text(x + 4, y + 1, word, col, F_TAG, bold=True)
    ch["_layout"]["notes"] = said
    ch["_layout"]["arrows"] = arrows
    for (x0, y0, x1, y1), v, col, label, name in placed:
        d.rounded_rectangle(P(x0, y0, x1, y1), radius=6 * K, fill=col)
        text(x0 + 13, y0 + 4, label, INK(col), F_TAG, bold=True)

    # 標題列：方向色牌＋時間，右邊是風險和風報比
    kind = {"SETUP": "SETUP ", "TEST": "TEST "}.get(ch.get("tag") or "", "")
    badge = ("60M " if h1 else "") + ("VIEW " if ctx else kind) + f"{'LONG' if long else 'SHORT'}"
    fill = RED if long else GREEN                              # 做多紅、做空綠
    if now:
        badge = f"NOW {'60M' if h1 else '5M'}"
        fill = {"bull": RED, "bear": GREEN}.get(now["bias"], (90, 96, 112))
    bw = tw(badge, F_HEAD) + 30
    d.rounded_rectangle(P(HX, 16, HX + bw, 56), radius=8 * K, fill=fill)
    text(HX + 15, 20, badge, (255, 255, 255), F_HEAD, bold=True)
    when = f"{ch.get('day', '')} {s.get('when', '')}".strip()
    text(HX + bw + 16, 22, when, TEXT, F_HEAD)
    stats = [(now["stage"], TEXT)] if now else [("RISK ", MUTED), (f"{s['risk']:.0f}", TEXT), ("    RR ", MUTED), ("-" if s.get("rr") is None else f"1:{s['rr']:g}", TEXT)]
    sx = W - 14 - sum(tw(a, F_HEAD) for a, _ in stats)
    for a, col in stats:
        text(sx, 22, a, col, F_HEAD)
        sx += tw(a, F_HEAD)
    lx, ly = HX + 2, 74                                         # 圖例
    for kind, col, name in (("box", CO["FVG"], "FVG"), ("box", CO["OB"], "OB"), ("dash", CO["MSS"], "MSS")):
        if now:
            has = {"FVG": zones or blo is not None, "OB": (zones and zones[0]["ob"]) or s.get("ob"), "SWEEP": s.get("ext_idx") is not None,
                   "PREV": s.get("pool") is not None, "MSS": s.get("pool") is not None}
            if not has[name]:
                continue
        elif name == "OB" and not (zones and zones[0]["ob"] if ctx else s.get("ob")):
            continue
        if ctx and name not in ("FVG", "OB"):
            continue
        if kind == "box":
            shade(lx, ly + 4, lx + 28, ly + 25, col, 105, 255)
            d = ImageDraw.Draw(img)
        elif kind == "tri":
            d.polygon(P(lx + 14, ly + 15 - 10 * up, lx + 3, ly + 15 + 8 * up, lx + 25, ly + 15 + 8 * up), fill=col)
        else:
            dash(ly + 15, lx, lx + 30, col, 7, 4, 1.5)
        shown = {"SWEEP": "SWEEP " + ("LOW" if long else "HIGH"), "PREV": "PREV " + ("LOW" if long else "HIGH")}.get(name, name)
        text(lx + 38, ly, shown, MUTED, F_SUB)
        lx += 38 + tw(shown, F_SUB) + 30

    out = img.convert("RGB").resize((W, H), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()


def send_photo_owner(png, caption=""):
    """傳圖片給管理者（TG_OWNER_ID）；沒設定就略過"""
    tok, cid = os.getenv("TG_BOT_TOKEN", "").strip(), os.getenv("TG_OWNER_ID", "").strip()
    if not tok or not cid:
        return False
    r = requests.post(f"https://api.telegram.org/bot{tok}/sendPhoto", data={"chat_id": cid, "caption": caption[:900]},
                      files={"photo": ("ict.png", png, "image/png")}, timeout=40)
    if not r.ok:
        print("ICT 圖片傳送失敗：", r.status_code, r.text[:100], flush=True)
    return r.ok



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
        self.ict = Ict(self)                               # ICT／SMC 判斷（取代舊的掃蕩）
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
        self.ict.end_session()              # 收盤當下就作廢未成交的設定（不要拖到下一盤第一根才通知）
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
        if s["tier"] in ("滯漲", "轉折", "破", "箱型", "二攻", "ICT"):
            return {"滯漲": "級別 放量滯漲", "轉折": "級別 結構轉換", "破": "級別 破全日高低", "箱型": "級別 箱型第二次出量", "二攻": "級別 二次上攻量縮", "ICT": "級別 ICT"}[s["tier"]]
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
        if s["tier"] == "ICT":
            return f"ICT {'做空' if s['dir'] == 'short' else '做多'} 掃 {f0(s['level'])}"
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
            self.ict.end_session()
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
        # 開盤 30 分鐘高低（日盤 08:45～09:15）
        if bar["sess"] == "0":
            if bar["t"] < 915:
                self.or_bars.append(bar)
            elif "or_hi" not in self.levels and len(self.or_bars) >= 6:
                ob_h, ob_l = max(self.or_bars, key=lambda b: b["h"]), min(self.or_bars, key=lambda b: b["l"])
                self.levels["or_hi"], self.levels["or_lo"] = ob_h["h"], ob_l["l"]
                self.level_t["or_hi"], self.level_t["or_lo"] = ob_h["t"], ob_l["t"]
        self.hist.append(bar)
        self._update_swings()                                  # 持倉「停損上移」提醒要用轉折點
        self.vols.append(bar.get("v"))
        return self.ict.on_bar(bar)                            # ICT／SMC 判斷（掃蕩＋MSS＋FVG／OB）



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
        s = None
        if _cfg("FUT_CURL_CFFI", True):                   # 連線指紋也裝成 Chrome（python 內建的連線方式很容易被防護層認出來）；沒裝這個套件就用一般的
            try:
                from curl_cffi import requests as _cr
                s = _cr.Session(impersonate="chrome")
                s.headers.update({k: v for k, v in _MIS_HEAD.items() if k != "User-Agent"})
                if not _MIS.get("told"):
                    _MIS["told"] = True
                    print("期交所報價：使用 Chrome 連線指紋（curl_cffi）", flush=True)
            except Exception as e:
                s = None
                if not _MIS.get("told"):
                    _MIS["told"] = True
                    print("期交所報價：curl_cffi 不能用，改用一般連線：", repr(e)[:80], flush=True)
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
        if r.status_code >= 400:                           # 出錯時把對方回的線索寫進 Logs（誰回的、Ray ID、內容開頭），之後才查得出原因
            h = r.headers
            print(f"期交所報價失敗 HTTP {r.status_code}　server={h.get('server')}　cf-ray={h.get('cf-ray')}　"
                  f"內容={str(r.text)[:60]!r}", flush=True)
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


def seed_bars(now, fetch=fetch_zip, files=2):
    """機器人剛啟動：從期交所最近幾天的逐筆檔組出 5分K（近月 TX），給 ICT 的 60 分方向先暖機用（不會發任何提醒）。
    一行一行讀、不把整個檔案放進記憶體；回傳照時間排好的 5分K 清單（跟 BarBuilder 的格式一樣）"""
    acc = {}                                      # {(到期月, 開始時間): [o, h, l, c, v, 第一筆時間, 最後一筆時間]}
    got, d = 0, now.date()
    for _ in range(max(8, files * 2)):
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
                    t, px, day = int(row[3].strip()), float(row[4].strip()), datetime.strptime(row[0].strip(), "%Y%m%d")
                    q = float(row[5].strip())
                except ValueError:
                    continue
                if not (84500 <= t <= 134500 or t >= 150000 or t < 50000):
                    continue
                b = _b5(t)
                st = datetime(day.year, day.month, day.day, b // 100, b % 100, tzinfo=TZ)
                k = (row[2].strip(), st)
                full = (day, t)
                a = acc.get(k)
                if a is None:
                    acc[k] = [px, px, px, px, q, full, full]
                else:
                    a[1], a[2] = max(a[1], px), min(a[2], px)
                    a[4] += q
                    if full < a[5]:
                        a[0], a[5] = px, full
                    if full >= a[6]:
                        a[3], a[6] = px, full
    vol = {}                                      # 每個盤、每個到期月的總量：同一個盤只用量最大的那個月
    sess_of = lambda st: ("0", st.date()) if 8 <= st.hour < 14 else ("1", st.date() if st.hour >= 12 else st.date() - timedelta(days=1))
    for (exp, st), a in acc.items():
        sk = sess_of(st)
        vol[(sk, exp)] = vol.get((sk, exp), 0) + a[4]
    best = {}
    for (sk, exp), v in vol.items():
        if sk not in best or v > vol[(sk, best[sk])]:
            best[sk] = exp
    out = []
    for (exp, st), a in acc.items():
        sk = sess_of(st)
        if best.get(sk) != exp or st + timedelta(minutes=5) > now:
            continue
        out.append((st, {"day": G.trade_day(st), "sess": sk[0], "t": st.hour * 100 + st.minute,
                         "o": a[0], "h": a[1], "l": a[2], "c": a[3], "v": a[4]}))
    out.sort(key=lambda x: x[0])
    return [b for _, b in out]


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

    def __init__(self, send, quote=quote_full, seed=seed_levels, official=quote_official, seed_bars=seed_bars, photo=None, store=None):
        self.send, self.quote, self.seed, self.official = send, quote, seed, official
        self.seed_bars = seed_bars
        self.photo = photo or send_photo_owner
        self._off_day = None                                    # 日盤剛收盤、還在等官方收盤價的交易日
        self.bb = BarBuilder()
        self.eng = Engine(load_levels())
        self.eng.pivot = self.eng.pivot or None
        if _cfg("FUT_LOG_ON", True):
            self.eng.journal = Journal()
        self.seeded = False
        self._bf_at, self._bf_n = None, 0                       # 補抓上個交易日資料：上次嘗試時間、已嘗試幾次
        self.store = store if store is not None else (BarStore() if getattr(G, "GH_TOKEN", "") else None)
        self._saved_key = None                                  # 最後一次存檔時的最後一根
        self._t0, self._late = None, [3, 10]                    # 啟動時間；開機後第幾分鐘再讀一次存檔（接舊主機最後存的）
        self._fill_at, self._fill_box, self._filling = None, None, False
        self._deep = False                                      # 60分用的長歷史抓過了沒
        self.bg = True                                          # 補缺口的下載放背景，不卡抓價
        self.warm_ok = False                                    # ICT 歷史 5分K 載入成功了沒（沒成功就沒有 60 分方向、發不出訊號）
        self._wm_at, self._wm_n = None, 0                       # 上次嘗試載入時間、已失敗幾次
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
        if True:
            G_.append(["ICT 判斷"] + self.eng.ict.status())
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
        self._warm(now)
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

    def _warm(self, now):
        """ICT 暖機：用期交所最近兩天的逐筆檔組 5分K，算出 60 分方向（不發任何訊號）。
        抓不到會自動重抓（前 6 次每 10 分鐘，之後每小時），第一次失敗與載入完成都傳訊息告訴你"""
        if self.warm_ok:
            return
        wait = 600 if self._wm_n <= 6 else 3600
        if self._wm_at is not None and (now - self._wm_at).total_seconds() < wait:
            return
        self._wm_at = now
        try:
            hist = self.seed_bars(now) or []
        except Exception as e:
            print("ICT 暖機失敗：", repr(e)[:120], flush=True)
            hist = []
        saved = self._load_saved()
        bars = union_bars(saved, [], hist)
        if len(bars) < _cfg("FUT_ICT_WARM_MIN", 100):          # 0 根或只抓到一小段：方向算不準，當成失敗
            self._wm_n += 1
            print(f"ICT 暖機：只有 {len(bars)} 根 5分K，稍後重抓（第 {self._wm_n} 次失敗）", flush=True)
            if self._wm_n == 1:
                self._tell(["⚠️ 歷史K抓不到", "ICT 訊號可能不會發", "系統會自動重抓", "補上後會再通知你"])
            return
        new = self.eng.ict.merged(saved, hist)
        self.eng.ict = new
        self.warm_ok = True
        bias = {"bull": "偏多", "bear": "偏空"}.get(new.bias, "未定")
        note = {"bull": "目前只發做多訊號", "bear": "目前只發做空訊號"}.get(new.bias, "方向明確前不發訊號")
        print(f"ICT 暖機：{len(bars)} 根 5分K，60分方向 {new.bias or '未定'}", flush=True)
        self._tell(["✅ 歷史K載入完成", f"共 {len(bars)} 根 5分K", f"60分方向 {bias}", note])

    def _load_saved(self):
        if self.store is None:
            return []
        try:
            return self.store.load()
        except Exception as e:
            print("5分K 存檔讀取失敗：", repr(e)[:100], flush=True)
            return []

    def _late_merge(self, now):
        """開機幾分鐘後再讀一次存檔：部署時舊主機會多跑一下，它最後存的幾根這時才看得到"""
        if self.store is None:
            return
        if self._t0 is None:
            self._t0 = now
        if not self._late or (now - self._t0).total_seconds() < self._late[0] * 60:
            return
        self._late.pop(0)
        saved = self._load_saved()
        if saved:
            self.eng.ict = self.eng.ict.merged(saved)

    def _fill_gaps(self, now):
        """最近有缺資料：每小時重抓一次期交所檔案，出來了就補上（通常收盤後才有當天的）"""
        box, self._fill_box = self._fill_box, None
        if box:
            self.eng.ict = self.eng.ict.merged(official=box)
        if not self.warm_ok or self._filling:
            return
        if not self._deep:                                      # 暖機成功後在背景多抓幾天，60分那套才夠看
            self._deep = True
            if self.seed_bars is seed_bars and self.eng.ict.h1 is not None and len(self.eng.ict.h1.b5) < _cfg("FUT_H1_WANT_BARS", 150):
                self._filling, self._fill_at = True, now

                def deep():
                    try:
                        self._fill_box = seed_bars(now, files=_cfg("FUT_H1_SEED_FILES", 10)) or None
                        print(f"60分歷史：抓到 {len(self._fill_box or [])} 根 5分K", flush=True)
                    except Exception as e:
                        print("60分歷史抓取失敗：", repr(e)[:100], flush=True)
                    finally:
                        self._filling = False

                threading.Thread(target=deep, daemon=True).start()
                return
        if self._fill_at is None:
            self._fill_at = now                              # 剛開機已經抓過一次
        if (now - self._fill_at).total_seconds() < 3600 or not find_gaps(self.eng.ict.b5[-300:], self.eng.ict.official):
            return
        self._fill_at, self._filling = now, True

        def go():
            try:
                self._fill_box = self.seed_bars(now) or None
            except Exception as e:
                print("補缺口失敗：", repr(e)[:100], flush=True)
            finally:
                self._filling = False

        if self.bg:
            threading.Thread(target=go, daemon=True).start()
        else:
            go()

    def _persist(self):
        """每完成一根 5分K 就存一次"""
        b5 = self.eng.ict.b5
        if self.store is None or not b5 or bar_key(b5[-1]) == self._saved_key:
            return
        self._saved_key = bar_key(b5[-1])
        self.store.save(b5[-BARS_KEEP:])

    def _tell(self, lines):
        try:
            self.send(lines)
        except Exception as e:
            print("通知傳送失敗：", repr(e)[:120], flush=True)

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

    def _charts(self):
        """取走剛發出的 ICT 訊號圖資料，在背景畫圖、傳 Telegram（失敗只印 log，不影響文字提醒）"""
        notes, self.eng.ict.notes = self.eng.ict.notes, []
        for L in notes:
            self._tell(L)
        chs, self.eng.ict.charts = self.eng.ict.charts, []
        for ch in chs:
            def go(ch=ch):
                try:
                    r_ = self.photo(ict_png(ch), ch["title"])
                    print("ICT 圖片已傳送" if r_ is not False else "ICT 圖片沒傳出去（TG_BOT_TOKEN／TG_OWNER_ID 沒設定，或 Telegram 拒絕）", flush=True)
                    if r_ is False:
                        self.send(["⚠️ ICT 圖片沒傳出去", "請看 Render Logs"])
                except Exception as e:
                    print("ICT 圖片失敗：", repr(e)[:120], flush=True)
                    try:
                        self.send(["⚠️ ICT 圖片失敗", (f"缺套件 {e.name}"[:20] if isinstance(e, ImportError) and getattr(e, "name", None) else repr(e)[:20])])             # 讓你在 Telegram 就看得到，不用翻 Logs
                    except Exception:
                        pass
            threading.Thread(target=go, daemon=True).start()

    def step(self, now=None):
        """回傳這一次送出的提醒數（測試用）；沒開盤時回 -1"""
        now = now or datetime.now(TZ)
        try:
            return self._step(now)
        finally:
            self._persist()

    def _step(self, now):
        n = 0
        self.ensure_levels(now)
        self._warm(now)
        self._late_merge(now)
        self._fill_gaps(now)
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
                self._charts()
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
        if q.get("last") is not None:
            try:                                                # ICT：價格一回到進場價就提醒（不等 5分K 收盤）
                ts_ = q.get("ts")
                for lines in self.eng.ict.on_tick(q["last"], ts_ if ts_ is not None and abs((ts_ - now).total_seconds()) <= 120 else now):
                    self.send(lines)
                    n += 1
            except Exception as e:
                print("ICT 即時判斷失敗：", repr(e)[:100], flush=True)
        try:
            n += self._handle_events()
            self._charts()
            n += self._hl_check(now, q)                         # 創本盤／夜盤新高、新低（其他資訊卡都已刪除）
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
            time.sleep(max(_cfg("FUT_SWEEP_POLL", 5), min(60, 2 * self.errs + _cfg("FUT_SWEEP_POLL", 5))) if self.errs else (_cfg("FUT_SWEEP_POLL", 5) if r != -1 else 30))   # 抓不到時越等越久，不要一直敲期交所


RUNNER = None


def journal_lines():
    """「期貨→掃蕩紀錄」：機器人在跑就用它記憶體裡的，不然讀存檔"""
    j = RUNNER.eng.journal if (RUNNER is not None and RUNNER.eng.journal) else Journal()
    return j.lines()


def _watch(x, d, price):
    """等掃蕩時要盯的價位：現價這一側最近、還沒被掃的那一個"""
    long = d == "long"
    sw = x._c("FUT_ICT_SWEEP_MIN", 10)
    c = [p for p in x._pools(d, x.n) if ((p["level"] - sw < price) if long else (p["level"] + sw > price))]
    if not c:
        return None
    return max(c, key=lambda p: p["level"]) if long else min(c, key=lambda p: p["level"])


def now_view(x, price):
    """一套 ICT（5 分或 60 分）目前走到哪：回傳 (文字卡, 圖資料)。文字用白話，沒看過這套的人也看得懂"""
    h1 = not x.HAS_H1
    head = "【60分】" if h1 else "【5分】"
    k = "60分K" if h1 else "5分K"
    if len(x.b5) < 20:
        return [head, "K棒還不夠 無法判斷"], None
    last = x.b5[-1]
    price = last["c"] if price is None else price
    bias = x.bias
    setups = sorted((dict(v) for v in list(x.setups)), key=lambda v: v["stage"] != "armed")
    live = [dict(v) for v in list(x.live)]
    s = setups[0] if setups else None
    L = [head, {"bull": "大方向偏多 只找做多", "bear": "大方向偏空 只找做空"}.get(bias, "大方向還不明")]
    if bias and x.bias_lv is not None:
        L.append(f"　{'站上' if bias == 'bull' else '跌破'} {f0(x.bias_lv)} 後翻{'多' if bias == 'bull' else '空'}")
    tags = [(price, "NOW")]
    zones, draw, stage = [], None, "NO BIAS"
    for v in setups:
        long = v["dir"] == "long"
        if v["stage"] == "armed":
            L += ["第4步 等回到進場價", f"　進場 {f0(v['entry'])}", f"　現價還差 {abs(price - v['entry']):.0f} 點",
                  f"　出場價 {f0(v['stop'])}", *x._target_lines(v), *(["⚠️ 風險偏大 自己判斷"] if v.get("wide") else [])]
        elif v.get("mss_idx") is None:
            left = max(x._c("FUT_ICT_MSS_BARS", 12) - (x.n - 1 - v["sweep_idx"]), 0)
            L += [f"第2步 等{'漲' if long else '跌'}回確認", "　前低跌破了" if long else "　前高衝過了",
                  f"　{'最低' if long else '最高'}到 {f0(v['ext'])}", f"　要有一根{k}",
                  f"　收盤{'站上' if long else '跌破'} {f0(v['ref'])}", f"　剩 {left} 根沒做到就作廢"]
        else:
            L += ["第3步 等缺口出現", f"　{'漲回' if long else '跌回'}確認過了",
                  f"　等急{'漲' if long else '跌'}留下缺口"]
    if s:
        long = s["dir"] == "long"
        if s["stage"] == "armed":
            stage, draw = "4/4 WAIT ENTRY", s
            names = (("FVG HIGH", s["fvg"][1]), ("FVG LOW", s["fvg"][0]))
            tags += [(s["stop"], "STOP"), (s["ext"], "SWEEP"), (s["target"], "TARGET")] + [(v, k) for k, v in names]
            tags.append((s["entry"], "ENTRY"))
        else:
            stage = "2/4 WAIT MSS" if s.get("mss_idx") is None else "3/4 WAIT FVG"
            draw = {k: v for k, v in s.items() if k not in ("entry", "stop", "target", "fvg", "ob")}
            tags += [(s["ext"], "SWEEP"), (s["ref"], "MSS")]
    if live:
        v = live[-1]
        L += [f"已進場 盯單中 {len(live)}筆", f"　{'做多' if v['dir'] == 'long' else '做空'} {f0(v['entry'])}",
              f"　出場價 {f0(v['stop'])}", f"　目標價 {'沒有參考點' if v['target'] is None else f0(v['target'])}"]
        if not s:
            stage, draw = "IN TRADE", {"entry": v["entry"], "stop": v["stop"], "target": v["target"], "tsrc": v.get("tsrc")}
            tags += [(v["entry"], "ENTRY"), (v["stop"], "STOP"), (v["target"], "TARGET")]
    if not s and not live:
        if not bias:
            L.append("　先不找進場")
        else:
            d = "long" if bias == "bull" else "short"
            long = d == "long"
            p = _watch(x, d, price)
            stage = "1/4 WAIT SWEEP"
            L.append(f"第1步 等{'跌破前低' if long else '衝過前高'}")
            if p:
                sw = x._c("FUT_ICT_SWEEP_MIN", 10)
                trig = p["level"] - sw if long else p["level"] + sw
                L += [f"　{'跌到' if long else '漲到'} {f0(trig)} 才算", f"　（前{'低' if long else '高'}是 {f0(p['level'])}）"]
                tags.append((p["level"], "WATCH"))
            else:
                L.append("　目前沒有可等的價位")
    if h1 and bias and not (draw and draw.get("fvg")):
        zones = sorted(x.zones("long" if bias == "bull" else "short"), key=lambda z: abs((z["lo"] + z["hi"]) / 2 - price))[:3]
    if h1:                                                     # 圖的範圍：60分看最近 70 根
        first = x.n - _cfg("FUT_H1_CHART_BARS", 70)
    else:                                                      # 5分看整個盤，剛開盤時至少 60 根
        first = x.n - 1
        while first > x.base and (x._bar(first - 1)["day"], x._bar(first - 1)["sess"]) == (last["day"], last["sess"]):
            first -= 1
        first = min(first, x.n - 60)
    if draw and draw.get("ext_idx") is not None:
        first = min(first, draw["ext_idx"] - 20)
    w0 = max(x.base, first)
    if draw and draw.get("target") is not None:
        w0 = x._prev_first(draw, w0)
    bars = [dict(b) for b in x.b5[w0 - x.base:]]
    day = (x.parent.b5[-1] if h1 else last)["day"]
    if h1:                                                     # 還沒收的這一根 60分K 也畫上去（只畫圖，判斷仍等收盤）
        c = x.parent.cur60
        if c is not None and (c["key"][0], c["key"][1], c["t"]) != (last["day"], last["sess"], last["t"]):
            bars.append({"day": c["key"][0], "sess": c["key"][1], "t": c["t"], "o": c["o"], "h": max(c["h"], price),
                         "l": min(c["l"], price), "c": price, "v": c.get("v")})
            L.append("最右邊那根還沒收")
    tags = [t for t in tags if t[0] is not None]
    if zones:
        tags += [(zones[0]["hi"], "FVG HIGH"), (zones[0]["lo"], "FVG LOW")]
    ob = (draw.get("ob") if draw else None) or (zones[0]["ob"] if zones else None)
    if ob:
        tags += [(ob[1], "OB HIGH"), (ob[0], "OB LOW")]
    ch = {"now": {"tags": tags, "stage": stage, "bias": bias}, "setup": draw, "start": w0, "bars": bars, "zones": zones,
          "tf": 60 if h1 else 5, "day": day, "tag": "", "gaps": [] if h1 else find_gaps(bars, x.official),
          "title": f"{'60分ICT' if h1 else '5分'} 現況圖　{day}"}
    return L, ch


def now_chart():
    """「期貨→現況圖」：用真實 K 棒畫出目前走到哪一步（不發訊號、不改任何狀態）。
    回傳 (文字卡, 傳圖函式或 None)：呼叫端先送文字、再叫函式傳圖，順序才不會亂"""
    r = RUNNER
    if r is None:
        return ["掃蕩提醒還沒啟動", "請稍後再按一次"], None
    now = datetime.now(TZ)
    x = r.eng.ict
    if len(x.b5) < 20:
        return ["歷史K棒還沒載入", "過幾分鐘再按一次"], None
    open_ = G.session_of(now) is not None
    price = r.last_q.get("last") if open_ and r.last_q else None
    last = x.b5[-1]
    head = "現價" if price is not None else "最後一根收"
    price = last["c"] if price is None else price             # 5分、60分兩張圖用同一個價格
    L = [f"📷 現況 {now:%H:%M}", f"{head} {f0(price)}", f"5分K到 {_hm(last['t'])} 那根"]
    charts = []
    for part in (x.h1, x):                                     # 先看大週期，再看 5 分
        if part is None:
            continue
        try:
            lines, ch = now_view(part, price)
        except Exception as e:
            print("現況圖判讀失敗：", repr(e)[:120], flush=True)
            lines, ch = ["⚠️ 這部分讀取失敗", "請再按一次"], None
        L += ["", *lines]
        if ch:
            charts.append(ch)

    def go():
        for ch in charts:
            try:
                if r.photo(ict_png(ch), ch["title"]) is False:
                    r._tell(["⚠️ 現況圖沒傳出去", "請看 Render Logs"])
            except Exception as e:
                print("現況圖失敗：", repr(e)[:120], flush=True)
                r._tell(["⚠️ 現況圖失敗", repr(e)[:20]])

    L += ["", "── 四步怎麼看 ──", "1 價格衝過前高或前低", "2 收盤拉回來確認", "3 急走留下缺口", "4 回到缺口才進場",
          "走完四步才會發訊號"]
    if not charts:
        return L, None
    return L + ["", "圖片接著傳 60分→5分"], lambda: threading.Thread(target=go, daemon=True).start()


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
