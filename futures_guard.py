"""futures_guard.py — 台指期風控提醒（只私訊管理者，不發群組）

1. Telegram 按鈕「期貨」：開倉/加碼、平倉/減碼、部位、行情、修正價格（含改出場價/目標價）、掃蕩紀錄、上限設定、測試圖、現況圖（部位由你輸入，機器人不會下單）
2. 背景監控（Render，bot_server.py 啟動）：有部位時每 20 秒抓期交所報價，算已實現＋浮動損益
   - 單日虧損達上限 70% 提醒一次、達上限每 5 分鐘一直提醒
   - 部位超過上限（大台等值口數）提醒
   - 離出場價 30 點內提醒、碰到出場價每 5 分鐘一直提醒
   - 收盤前（日盤 13:30、夜盤 04:50）還有部位就提醒
3. 部位存檔：記憶體＋GitHub 的 futures_state.json（Render 環境變數 FUT_GH_TOKEN，沒有就用 GH_TOKEN；
   要有 Contents 讀寫權限）。存不進 GitHub 時，結果卡片與「部位」卡片會寫「只存在記憶體」，因為機器人重啟後部位會不見
所有數字都在 config.py 的 FUT_ 開頭。
"""
import base64
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

import config as cfg

TZ = ZoneInfo("Asia/Taipei")
STATE_NAME = "futures_state.json"
GH_REPO = os.getenv("GH_REPO", "liutheway-lab/StockHunter")
GH_BRANCH = os.getenv("GH_BRANCH", "main")
GH_TOKEN = (os.getenv("FUT_GH_TOKEN") or os.getenv("GH_TOKEN") or "").strip()      # FUT_GH_TOKEN：專門存期貨部位用的 token（不影響原本的 GH_TOKEN）
LOCAL_FILE = "/tmp/futures_state.json"
MIS_URL = "https://mis.taifex.com.tw/futures/api/getQuoteList"
ENTRY = "期貨"
ABORT = {"追蹤", "移除", "調價", "查價", "持股", "說明", "清畫面", "管理者", "更多", "股票"}      # 做到一半按了別的功能：中止這一串
KINDS = ["大台", "小台", "微台"]
SIDES = ["多", "空"]

_lock = threading.RLock()
_STATE = {"data": None, "loaded_at": 0.0, "warned": False, "dirty": False, "err": ""}
FG_S = {}            # {chat id: 目前問到哪一步}


# ───────────── 純計算（好測試）─────────────
def empty_state(now=None):
    now = now or datetime.now(TZ)
    return {"day": trade_day(now), "realized": 0.0, "positions": []}


def trade_day(now):
    """期貨交易日：夜盤 15:00 起算下一個交易日；週末往後推到週一"""
    d = now.date()
    if now.hour >= 15:
        d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


def session_of(now):
    """目前是哪個盤：'0'＝日盤 08:45～13:45、'1'＝夜盤 15:00～隔天 05:00、None＝沒開盤"""
    wd, hm = now.weekday(), (now.hour, now.minute)
    if wd < 5 and (8, 45) <= hm < (13, 45):
        return "0"
    if wd < 5 and hm >= (15, 0):
        return "1"
    if 1 <= wd <= 5 and hm < (5, 0):
        return "1"
    return None


def roll_day(st, now):
    """新的交易日：已實現損益歸零，部位照舊（留倉）"""
    d = trade_day(now)
    if st.get("day") != d:
        st["day"], st["realized"] = d, 0.0
    return st


def eq_lots(p):
    return p["qty"] * cfg.FUT_EQ.get(p["kind"], 1.0)


def exposure(st):
    return sum(eq_lots(p) for p in st["positions"])


def pts(p, price):
    return (price - p["avg"]) * (1 if p["side"] == "多" else -1)


def ptxt(x, sign=False):
    """點數：保留一位小數（88.5 點不會變成 88 或 89），整數不帶 .0"""
    r = round(x, 1)
    t = f"{r:+,.1f}" if sign else f"{r:,.1f}"
    return t[:-2] if t.endswith(".0") else t


def money(p, price):
    return pts(p, price) * cfg.FUT_POINT.get(p["kind"], 200) * p["qty"]


def unrealized(st, price):
    return sum(money(p, price) for p in st["positions"])


def find_pos(st, kind, side):
    for p in st["positions"]:
        if p["kind"] == kind and p["side"] == side:
            return p
    return None


def open_pos(st, kind, side, qty, price, stop):
    """開倉或加碼（同一種合約、同方向合併成一筆，均價加權）"""
    p = find_pos(st, kind, side)
    if p:
        p["avg"] = (p["avg"] * p["qty"] + price * qty) / (p["qty"] + qty)
        p["qty"] += qty
        if stop is not None:
            p["stop"] = stop
    else:
        st["positions"].append({"kind": kind, "side": side, "qty": qty, "avg": price, "stop": stop})
    p = find_pos(st, kind, side)
    auto_risk(p)
    return p


def auto_risk(p):
    """1R＝成本到「還沒鎖利的出場價」的點數；已經有 R 就不改（出場價上移後 R 不變）"""
    if not p.get("risk") and p.get("stop") is not None:
        d = pts(p, p["stop"])
        if d < 0:
            p["risk"] = -d


def r_levels(p):
    """2R、4R 的價位（做空往下）"""
    risk = p.get("risk")
    if not risk:
        return []
    sg = 1 if p["side"] == "多" else -1
    return [(k, p["avg"] + sg * k * risk) for k in (2, 4)]


def mark_passed(p, price):
    """設定 R 的當下價格已經過的倍數，不再提醒（避免一次補跳好幾則）"""
    if price is None:
        return
    p["rdone"] = [k for k, lv in r_levels(p) if (price >= lv if p["side"] == "多" else price <= lv)]


def close_pos(st, p, qty, price):
    """平倉 qty 口，回傳這次實現的損益（元）"""
    qty = min(qty, p["qty"])
    gain = pts(p, price) * cfg.FUT_POINT.get(p["kind"], 200) * qty
    st["realized"] += gain
    p["qty"] -= qty
    if p["qty"] <= 0:
        st["positions"].remove(p)
    return gain


def evaluate(st, price, now):
    """回傳要提醒的清單 [(key, 文字, 重複秒數或 None)]；None＝同一個交易日只提醒一次"""
    out = []
    day = st.get("day", "")
    total = st["realized"] + unrealized(st, price)
    lim = cfg.FUT_DAILY_LOSS
    head = f"單日損益 {total:+,.0f}\n上限 -{lim:,.0f}"
    if total <= -lim:
        out.append(("limit", f"🚨 單日虧損已達上限\n{head}\n請先處理部位", cfg.FUT_REPEAT_SEC))
    elif total <= -lim * cfg.FUT_WARN_PCT:
        out.append((f"warn-{day}", f"⚠️ 單日虧損已達上限 {cfg.FUT_WARN_PCT:.0%}\n{head}", None))
    ex = exposure(st)
    if ex > cfg.FUT_MAX_EQ + 1e-9:
        out.append((f"size-{day}-{ex:g}", f"⚠️ 部位超過上限\n目前 {ex:g} 口大台等值\n上限 {cfg.FUT_MAX_EQ:g} 口", 1800))
    for p in st["positions"]:
        nm = f"{p['side']} {p['kind']} {p['qty']}口"
        for k, lv in r_levels(p):
            if k in p.get("rdone", []):
                continue
            if (price >= lv) if p["side"] == "多" else (price <= lv):
                tip = ("可考慮先收 1 口\n剩下的出場價上移" if p["qty"] >= 2 else "可考慮出場價上移保本") if k == 2 else "可考慮再收一些\n或跟著轉折低點" if p["side"] == "多" else "可考慮再收一些\n或跟著轉折高點"
                out.append((f"rhit|{p['kind']}|{p['side']}|{k}", f"🎯 到 {k}R\n{nm}\n{k}R {lv:,.0f}｜現價 {price:,.0f}\n{tip}", None))
        tg = p.get("target")
        if tg is not None:
            tgap = (tg - price) if p["side"] == "多" else (price - tg)
            if tgap <= 0:
                out.append((f"targethit-{p['kind']}-{p['side']}", f"🎯 已到目標價\n{nm}\n目標價 {tg:,.0f}｜現價 {price:,.0f}\n要不要落袋？", cfg.FUT_REPEAT_SEC))
            elif tgap <= cfg.FUT_STOP_NEAR:
                out.append((f"targetnear-{day}-{p['kind']}-{p['side']}", f"🎯 接近目標價\n{nm}\n目標價 {tg:,.0f}｜現價 {price:,.0f}\n只剩 {tgap:.0f} 點", 900))
        for tp in p.get("tps") or []:
            if tp.get("done"):
                continue
            if (price >= tp["px"]) if p["side"] == "多" else (price <= tp["px"]):
                tp["done"] = True
                out.append((f"tphit|{p['kind']}|{p['side']}|{tp['px']}", f"🎯 到分批目標\n{nm}\n目標價 {tp['px']:,.0f}｜現價 {price:,.0f}\n建議出 {tp['qty']} 口", None))
        for lad in p.get("ladder") or []:
            if lad.get("done"):
                continue
            if (price >= lad["at"]) if p["side"] == "多" else (price <= lad["at"]):
                lad["done"] = True
                p["stop"] = lad["to"]
                out.append((f"ladder|{p['kind']}|{p['side']}|{lad['at']}", f"🔁 出場價上移\n{nm}\n到 {lad['at']:,.0f}，出場價改到 {lad['to']:,.0f}\n現價 {price:,.0f}", None))
        if p.get("stop") is None:
            continue
        gap = (price - p["stop"]) if p["side"] == "多" else (p["stop"] - price)
        name = f"{p['side']} {p['kind']} {p['qty']}口"
        if gap <= 0:
            out.append((f"stophit-{p['kind']}-{p['side']}", f"🛑 已碰到出場價1\n{name}\n出場價1 {p['stop']:,.0f}｜現價 {price:,.0f}", cfg.FUT_REPEAT_SEC))
        elif gap <= cfg.FUT_STOP_NEAR:
            out.append((f"stopnear-{day}-{p['kind']}-{p['side']}", f"⚠️ 接近出場價1\n{name}\n出場價1 {p['stop']:,.0f}｜現價 {price:,.0f}\n只剩 {gap:.0f} 點", 900))
    hm = (now.hour, now.minute)
    for p in st["positions"]:
        e2 = p.get("exit2")
        if not e2:
            continue
        g2 = (price - e2["px"]) if p["side"] == "多" else (e2["px"] - price)
        q2 = f"\n出 {e2['qty']} 口" if e2.get("qty") else ""
        nm2 = f"{p['side']} {p['kind']} {p['qty']}口"
        if g2 <= 0:
            out.append((f"exit2hit-{p['kind']}-{p['side']}", f"🛑 已碰到出場價2\n{nm2}\n出場價 {e2['px']:,.0f}｜現價 {price:,.0f}{q2}", cfg.FUT_REPEAT_SEC))
        elif g2 <= cfg.FUT_STOP_NEAR:
            out.append((f"exit2near-{day}-{p['kind']}-{p['side']}", f"⚠️ 接近出場價2\n{nm2}\n出場價 {e2['px']:,.0f}｜現價 {price:,.0f}\n只剩 {g2:.0f} 點{q2}", 900))
    if st["positions"]:
        if (13, 30) <= hm < (13, 45):
            out.append((f"close-day-{day}", "⏰ 日盤 13:45 收盤\n你還有期貨部位\n要留倉嗎？", None))
        if (4, 50) <= hm < (5, 0):
            out.append((f"close-night-{day}", "⏰ 夜盤 05:00 收盤\n你還有期貨部位\n要留倉嗎？", None))
    return out


def due(sent, key, repeat, now_ts):
    """第一次一定提醒；repeat 秒數到了才再提醒；repeat 是 None 就只提醒一次"""
    last = sent.get(key)
    if last is None or (repeat and now_ts - last >= repeat):
        sent[key] = now_ts
        return True
    return False


# ───────────── 報價（期交所，免費）─────────────
def _num(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


MONTH_CODE = "ABCDEFGHIJKL"          # 1 月＝A … 12 月＝L


def expiry_of(sid, now):
    """TXFK6-F → 2026/11 合約的到期日（每月第 3 個星期三）；看不懂回 None"""
    try:
        month = MONTH_CODE.index(sid[3]) + 1
        year = now.year // 10 * 10 + int(sid[4])
        if year < now.year - 1:
            year += 10
    except Exception:
        return None
    first = datetime(year, month, 1, tzinfo=TZ)
    wed = [first + timedelta(days=i) for i in range(21) if (first + timedelta(days=i)).weekday() == 2]
    return wed[2].date()


def pick_near(qs, now):
    """近月合約：還沒到期、到期日最近的那一個（到期日 13:30 結算後算過期）；判斷不出來就用成交量最大的"""
    cands = [q for q in qs if re.fullmatch(r"TXF[A-L]\d-[FM]", str(q.get("SymbolID", ""))) and _num(q.get("CLastPrice"))]
    if not cands:
        return None
    best = None
    for q in cands:
        ex = expiry_of(str(q["SymbolID"]), now)
        if ex is None or ex < now.date() or (ex == now.date() and (now.hour, now.minute) >= (13, 30)):
            continue
        if best is None or ex < best[0]:
            best = (ex, q)
    return best[1] if best else max(cands, key=lambda x: _num(x.get("CTotalVolume")) or 0)


_MIS = {"s": None}
_MIS_HEAD = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
             "Accept": "application/json, text/plain, */*", "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
             "Content-Type": "application/json;charset=UTF-8", "Origin": "https://mis.taifex.com.tw",
             "Referer": "https://mis.taifex.com.tw/futures/"}


def _mis_session():
    """像瀏覽器一樣：完整標頭、先逛一次首頁拿 cookie、重複使用同一個連線（以前只送 'Mozilla/5.0'，容易被當成機器人）"""
    s = _MIS["s"]
    if s is None:
        s = requests.Session()
        s.headers.update(_MIS_HEAD)
        try:
            s.get("https://mis.taifex.com.tw/futures/", timeout=10, headers={"Accept": "text/html,application/xhtml+xml,*/*"})
        except Exception:
            pass
        _MIS["s"] = s
    return s


def quote(now=None):
    """近月台指期最新價。日盤、夜盤各用自己的行情；沒開盤回 None"""
    now = now or datetime.now(TZ)
    mt = session_of(now)
    if mt is None:
        return None
    body = {"MarketType": mt, "SymbolType": "F", "KindID": "1", "CID": "TXF",
            "ExpireMonth": "", "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"}
    s = _mis_session()
    try:
        r = s.post(MIS_URL, json=body, timeout=15)
        r.raise_for_status()
        j = r.json()
    except Exception:
        _MIS["s"] = None                                  # 出錯就丟掉這個連線（含 cookie），下次重新建一個
        raise
    if str(j.get("RtCode")) != "0":
        raise ValueError(f"期交所回應異常：{j.get('RtMsg')}")
    q = pick_near((j.get("RtData") or {}).get("QuoteList") or [], now)
    if q is None:
        raise ValueError("查無報價")
    return _num(q.get("CLastPrice"))


# ───────────── 存檔（記憶體＋GitHub）─────────────
def _gh(method, name=STATE_NAME, **kw):
    return requests.request(method, f"https://api.github.com/repos/{GH_REPO}/contents/{name}", timeout=20,
                            headers={"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json",
                                     "X-GitHub-Api-Version": "2022-11-28"}, **kw)


def _gh_load():
    """回傳 (狀態或 None, sha)。檔案還不存在回 ({}, None)；連不上拋例外"""
    r = _gh("GET", params={"ref": GH_BRANCH})
    if r.status_code == 404:
        return {}, None
    r.raise_for_status()
    j = r.json()
    return json.loads(base64.b64decode(j["content"]).decode("utf-8")), j.get("sha")


def _e2line(p):
    """修正出場價1時，一併顯示出場價2（兩個各自獨立，改一個不會動到另一個）"""
    e2 = p.get("exit2")
    if not e2:
        return []
    return [f"　出場價2 {fmt(e2['px'])}（沒動）"] + ([f"　　到價出 {e2['qty']} 口"] if e2.get("qty") else [])


def _clear_hint(p, key):
    """出場價／目標價已經有值才提示「清除」可以清掉；還沒設就不出現"""
    return ["要清掉就按「清除」"] if p.get(key) is not None else []


def _clear_kb(p, key):
    return [["清除"]] if p.get(key) is not None else []


def _gh_save(st):
    sha = None
    try:
        r = _gh("GET", params={"ref": GH_BRANCH})
        if r.status_code == 200:
            sha = r.json().get("sha")
    except Exception:
        pass
    body = {"message": "更新期貨部位", "branch": GH_BRANCH,
            "content": base64.b64encode(json.dumps(st, ensure_ascii=False, indent=1).encode("utf-8")).decode("ascii")}
    if sha:
        body["sha"] = sha
    r = _gh("PUT", json=body)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"GitHub 存檔失敗 {r.status_code} {r.text[:100]}")


def gh_read(name):
    """讀 GitHub 上的 JSON 檔（掃蕩紀錄用）。檔案還不存在回 None；沒有 token 或連不上會拋例外"""
    if not GH_TOKEN:
        raise RuntimeError("沒有 token")
    r = _gh("GET", name, params={"ref": GH_BRANCH})
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return json.loads(base64.b64decode(r.json()["content"]).decode("utf-8"))


def gh_write(name, obj, msg="更新紀錄"):
    """把 JSON 存到 GitHub；失敗拋例外"""
    if not GH_TOKEN:
        raise RuntimeError("沒有 token")
    sha = None
    r = _gh("GET", name, params={"ref": GH_BRANCH})
    if r.status_code == 200:
        sha = r.json().get("sha")
    body = {"message": msg, "branch": GH_BRANCH,
            "content": base64.b64encode(json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8")).decode("ascii")}
    if sha:
        body["sha"] = sha
    r = _gh("PUT", name, json=body)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"GitHub 存檔失敗 {r.status_code}")


def get_state(max_age=120, send=None):
    """取得目前部位。記憶體優先；超過 max_age 秒會再從 GitHub 讀一次（連不上就沿用記憶體）"""
    with _lock:
        now = time.time()
        if _STATE["data"] is None or (GH_TOKEN and not _STATE["dirty"] and now - _STATE["loaded_at"] > max_age):
            data = None
            if GH_TOKEN:
                try:
                    data, _ = _gh_load()
                except Exception as e:
                    print("期貨部位讀取失敗：", repr(e)[:120], flush=True)
            if data is None and _STATE["data"] is None:
                try:
                    with open(LOCAL_FILE, encoding="utf-8") as f:
                        data = json.load(f)
                except Exception:
                    data = None
            if data is not None:
                _STATE["data"] = data or empty_state()
            elif _STATE["data"] is None:
                _STATE["data"] = empty_state()
            _STATE["loaded_at"] = now
        st = _STATE["data"]
        for k, v in empty_state().items():
            st.setdefault(k, v)
        roll_day(st, datetime.now(TZ))
        return st


def why_short(e):
    """存不進 GitHub 的原因，翻成一行白話（卡片上顯示，不用去看 Render 記錄）"""
    m = str(e)
    if "401" in m:
        return "401 token 不對或過期"
    if "403" in m:
        return "403 token 沒有 Contents 寫入權限"
    if "404" in m:
        return "404 token 看不到這個 repo"
    if "409" in m or "422" in m:
        return "衝突 " + m[-30:]
    return m[:40] if m else type(e).__name__


def save_state(st, send=None):
    """存起來。回傳 True＝GitHub 也存好了；False＝只存在記憶體（會私訊提醒一次）"""
    with _lock:
        _STATE["data"] = st
        _STATE["loaded_at"] = time.time()
        try:
            with open(LOCAL_FILE, "w", encoding="utf-8") as f:
                json.dump(st, f, ensure_ascii=False)
        except Exception:
            pass
        ok = False
        if GH_TOKEN:
            try:
                _gh_save(st)
                ok = True
                _STATE["warned"] = False
                _STATE["err"] = ""
            except Exception as e:
                print("期貨部位存檔失敗：", repr(e)[:160], flush=True)
                _STATE["err"] = why_short(e)
        else:
            _STATE["err"] = "沒讀到 token"
        _STATE["dirty"] = bool(GH_TOKEN) and not ok          # GitHub 沒存成功：先不要用它的舊資料蓋掉記憶體
        return ok                                            # 沒存到 GitHub 時，結果卡片與「部位」卡片會直接寫「只存在記憶體」，不再另外傳訊息吵你


# ───────────── 畫面 ─────────────
def fmt(x):
    return f"{x:,.2f}".rstrip("0").rstrip(".")


def label(p):
    return f"{p['side']} {p['kind']} {p['qty']}口 @{fmt(p['avg'])}"


def persisted():
    """部位有沒有存到 GitHub（機器人重啟後還在）"""
    return bool(GH_TOKEN) and not _STATE["dirty"]


def status_lines(st, price=None, now=None):
    now = now or datetime.now(TZ)
    L = [f"📈 期貨部位　{now:%H:%M}"]
    if not st["positions"]:
        L.append("目前沒有部位")
    for p in st["positions"]:
        L.append(label(p))
        if price is not None:
            L.append(f"　現價 {price:,.0f}｜{ptxt(pts(p, price), True)} 點")
            L.append(f"　損益 {money(p, price):+,.0f}")
        if p.get("stop") is not None:
            gap = (price - p["stop"]) if (price is not None and p["side"] == "多") else ((p["stop"] - price) if price is not None else None)
            L.append(f"　出場價1 {fmt(p['stop'])}" + (f"（差 {ptxt(gap)} 點）" if gap is not None else ""))
            L += stop_note(p)
        else:
            L.append("　出場價1 未設")
        e2 = p.get("exit2")
        if e2:
            g2 = None if price is None else ((price - e2["px"]) if p["side"] == "多" else (e2["px"] - price))
            L.append(f"　出場價2 {fmt(e2['px'])}" + (f"（差 {ptxt(g2)} 點）" if g2 is not None else ""))
            if e2.get("qty"):
                L.append(f"　　到價出 {e2['qty']} 口")
        L += r_lines(p, price)
        if p.get("target") is not None:
            tg = p["target"]
            tgap = (tg - price) if (price is not None and p["side"] == "多") else ((price - tg) if price is not None else None)
            L.append(f"　目標價 {fmt(tg)}" + (f"（差 {tgap:,.0f} 點）" if tgap is not None else ""))
        for tp in p.get("tps") or []:
            L.append(f"　分批目標 {fmt(tp['px'])} 出{tp['qty']}口" + (" ✓" if tp.get("done") else ""))
        for lad in p.get("ladder") or []:
            L.append(f"　出場階梯 {fmt(lad['at'])}→{fmt(lad['to'])}" + (" ✓" if lad.get("done") else ""))
    total = st["realized"] + (unrealized(st, price) if price is not None else 0)
    L.append("")
    L.append(f"今日已實現 {st['realized']:+,.0f}")
    if price is not None:
        L.append(f"今日合計　 {total:+,.0f}")
        L.append(f"虧損上限　 -{cfg.FUT_DAILY_LOSS:,.0f}（用掉 {max(0, -total) / cfg.FUT_DAILY_LOSS:.0%}）")
    else:
        L.append(f"虧損上限　 -{cfg.FUT_DAILY_LOSS:,.0f}")
        L.append("（目前沒有即時報價）")
    L.append(f"部位　　　 {exposure(st):g}／{cfg.FUT_MAX_EQ:g} 口大台等值")
    if not persisted():
        L += ["", "⚠️ 部位只存在記憶體", "機器人重啟後會不見"] + ([f"原因 {_STATE['err']}"] if _STATE.get("err") else [])
    return L


def r_lines(p, price=None):
    if not p.get("risk"):
        return []
    L = [f"　1R = {p['risk']:g} 點"]
    for k, lv in r_levels(p):
        g = None if price is None else ((lv - price) if p["side"] == "多" else (price - lv))
        L.append(f"　{k}R {fmt(lv)}" + ("" if g is None else (f"（差 {ptxt(g)} 點）" if g > 0 else " ✓已到")))
    return L


def _parse_tps(text, p):
    """分批目標：「價格 口數」用逗號分隔；最後一組可以只寫價格（剩下的全部）。回傳 (清單, 錯誤訊息)"""
    items = [x.strip() for x in re.split(r"[,，]", text) if x.strip()]
    if not items:
        return None, "請輸入至少一組"
    out = []
    for i, it in enumerate(items):
        parts = it.split()
        if not re.fullmatch(r"\d+(\.\d+)?", parts[0]):
            return None, f"價格看不懂：{it}"
        px = float(parts[0])
        if (px <= p["avg"]) if p["side"] == "多" else (px >= p["avg"]):
            return None, f"目標價要在成本的獲利那一側：{it}"
        if len(parts) >= 2:
            if not re.fullmatch(r"\d+", parts[1]) or int(parts[1]) <= 0:
                return None, f"口數看不懂：{it}"
            q = int(parts[1])
        elif i == len(items) - 1:
            q = None
        else:
            return None, f"只有最後一組可以省略口數：{it}"
        out.append([px, q])
    if out[-1][1] is None:
        rest = p["qty"] - sum(q for _, q in out[:-1])
        if rest <= 0:
            return None, "口數超過部位"
        out[-1][1] = rest
    if sum(q for _, q in out) > p["qty"]:
        return None, f"口數加起來超過 {p['qty']} 口"
    return [{"px": px, "qty": q, "done": False} for px, q in out], None


def _parse_ladder(text, p):
    """出場階梯：「到價 出場價改到」用逗號分隔，例如 44500 44350, 44700 44500。到價要在成本的獲利那一側。"""
    items = [x.strip() for x in re.split(r"[,，]", text) if x.strip()]
    if not items:
        return None, "請輸入至少一組"
    out = []
    for it in items:
        parts = it.split()
        if len(parts) != 2 or not all(re.fullmatch(r"\d+(\.\d+)?", x) for x in parts):
            return None, f"格式：到價 出場價改到，看不懂：{it}"
        at, to = float(parts[0]), float(parts[1])
        if (at <= p["avg"]) if p["side"] == "多" else (at >= p["avg"]):
            return None, f"到價要在成本的獲利那一側：{it}"
        out.append({"at": at, "to": to, "done": False})
    return out, None


def stop_note(p):
    """出場價相對成本的說明。每口的點數是「一口」的距離；下面一行是全部口數加總的點數和金額"""
    if p.get("stop") is None:
        return []
    d = pts(p, p["stop"])
    q = p["qty"]
    mny = d * cfg.FUT_POINT.get(p["kind"], 200) * q
    if d == 0:
        return ["　出場價在成本價"]
    head = "鎖定獲利" if d > 0 else "最多虧"
    return [f"　{head} 每口 {ptxt(abs(d))} 點", f"　{q}口共 {ptxt(d * q, True)} 點 {mny:+,.0f} 元"]


def limits_lines():
    return ["🛡 上限設定", f"單日虧損上限 {cfg.FUT_DAILY_LOSS:,.0f} 元", f"最大部位 {cfg.FUT_MAX_EQ:g} 口大台等值",
            "（小台 0.25 口、微台 0.05 口）", f"虧損 {cfg.FUT_WARN_PCT:.0%} 先提醒", f"離出場價 {cfg.FUT_STOP_NEAR} 點內提醒",
            "要改請改 config.py 的 FUT_"]


# ───────────── Telegram 按鈕流程 ─────────────
def reset(cid, ctx=None):
    FG_S.pop(cid, None)
    if ctx:
        ctx["SESSIONS"].pop(cid, None)


def _price(t):
    try:
        v = float(t.replace(",", ""))
    except ValueError:
        return None
    return v if 1000 <= v <= 200000 else None


def handle(cid, text, mid0, ctx):
    """回傳 True＝這則訊息已經處理（呼叫端不用再處理）。ctx 由 intraday.py 傳入：send、kb、pre、delete、SESSIONS、TRACK"""
    t = (text or "").strip()
    if t != ENTRY and cid not in FG_S:
        return False
    send, kb, pre, delete = ctx["send"], ctx["kb"], ctx["pre"], ctx["delete"]
    S, TRACK = ctx["SESSIONS"], ctx["TRACK"]

    def ask(msg, rows):
        send(cid, msg, kb(rows + [["取消"]]))

    def finish(lines=None, notice=None):
        FG_S.pop(cid, None)
        S.pop(cid, None)
        delete(cid, TRACK.pop(cid, []))
        if lines:
            send(cid, pre(lines), None, True)
        if notice:
            send(cid, notice)

    if t == ENTRY:
        FG_S[cid] = {"flow": "menu"}
        S[cid] = {"flow": "fut"}
        TRACK[cid] = [mid0]
        ask("📈 期貨\n要做什麼？", [["開倉/加碼", "平倉/減碼"], ["持倉部位", "行情訊息"], ["修正價格/部位", "掃蕩紀錄"], ["上限設定", "測試圖"], ["現況圖"]])
        return True

    TRACK.setdefault(cid, []).append(mid0)
    if t == "取消":
        finish(notice="已取消")
        return True
    if t in ABORT:
        finish()
        return False                                   # 讓原本的功能照常處理這個按鈕

    f = FG_S[cid]
    st = get_state(send=ctx.get("alert"))
    flow, step = f["flow"], f.get("step")

    def current_price():
        try:
            return quote()
        except Exception as e:
            print("期貨報價失敗：", repr(e)[:100], flush=True)
            return None

    def done_save(lines, extra=None):
        ok = save_state(st, ctx.get("alert"))
        if extra:
            lines = lines + extra
        if not ok:
            lines = lines + ["", "⚠️ 只存在記憶體"] + ([f"原因 {_STATE['err']}"] if _STATE.get("err") else [])
        finish(lines)

    if flow == "menu":
        if t in ("開倉", "開倉/加碼"):
            FG_S[cid] = {"flow": "open", "step": "side"}
            ask("做多還是做空？", [SIDES])
        elif t in ("平倉", "平倉/減碼", "停損", "改停損價", "停利/停損"):
            if not st["positions"]:
                finish(notice="目前沒有期貨部位")
            else:
                FG_S[cid] = {"flow": "close" if t in ("平倉", "平倉/減碼") else "stop", "step": "pick"}
                ask("哪一筆？", [[label(p)] for p in st["positions"]])
        elif t in ("部位", "持倉部位"):
            finish(status_lines(st, current_price()))
        elif t in ("價位", "行情", "行情訊息"):                                    # 現價、今盤高低、各個關鍵價位（掃蕩提醒在盯的）
            try:
                import futures_sweep as SW
                finish(SW.status_lines())
            except Exception as e:
                finish(["價位暫時查不到", type(e).__name__])
        elif t in ("修正", "修正價格", "修正價格/部位"):                                     # 輸入錯誤或測試用：改成本價、改口數、今日損益歸零
            FG_S[cid] = {"flow": "fix", "step": "what"}
            ask("要修正什麼？", [["改成本價", "改口數"], ["改出場價/目標價", "今日損益歸零"]])
        elif t in ("風控設定", "上限設定"):
            finish(limits_lines())
        elif t == "測試圖":                                                # 傳一張假資料的圖，確認訊號圖傳得到
            try:
                import futures_sweep as SW
                finish(SW.test_chart())
            except Exception as e:
                finish(["測試圖暫時不能用", type(e).__name__])
        elif t == "現況圖":                                                # 用真實 K 棒畫目前走到哪一步
            try:
                import futures_sweep as SW
                finish(SW.now_chart())
            except Exception as e:
                finish(["現況圖暫時不能用", type(e).__name__])
        elif t == "掃蕩紀錄":                                              # 每次掃蕩提醒自動記錄，之後統計順勢／逆勢哪個好用
            try:
                import futures_sweep as SW
                finish(SW.journal_lines())
            except Exception as e:
                finish(["掃蕩紀錄暫時查不到", type(e).__name__])
        else:
            ask("請按下面的按鈕", [["開倉/加碼", "平倉/減碼"], ["持倉部位", "行情訊息"], ["修正價格/部位", "掃蕩紀錄"], ["上限設定", "測試圖"], ["現況圖"]])
        return True

    if flow == "open":
        if step == "side":
            if t not in SIDES:
                ask("請按「多」或「空」", [SIDES])
            else:
                f.update(side=t, step="kind")
                ask("哪一種合約？\n（大台一點 200 元）", [KINDS])
        elif step == "kind":
            if t not in KINDS:
                ask("請按下面的按鈕", [KINDS])
            else:
                f.update(kind=t, step="qty")
                ask("幾口？\n按下面的數字，或自己輸入", [["1", "2"]])
        elif step == "qty":
            if not re.fullmatch(r"\d{1,3}", t) or int(t) < 1:
                ask("請輸入口數（整數）\n例：1", [])
            else:
                f.update(qty=int(t), step="price")
                ask("成交價多少？\n例：44000", [])
        elif step == "price":
            v = _price(t)
            if v is None:
                ask("價格看起來不對\n請輸入台指期的點數\n例：44000", [])
            else:
                f.update(price=v, step="stop")
                ask("出場價1多少？\n不想設就按「不設」", [["不設"]])
        elif step == "stop":
            if t == "不設":
                stop = None
            else:
                stop = _price(t)
                if stop is None:
                    ask("價格看起來不對\n請輸入出場價1，或按「不設」", [["不設"]])
                    return True
                ref = current_price() or f["price"]               # 有現價就跟現價比（出場價可以設在成本價另一側鎖利，只要不會馬上被打到）
                if (f["side"] == "多" and stop >= ref) or (f["side"] == "空" and stop <= ref):
                    ask(f"做{f['side']}的出場價1\n要在現價{'下' if f['side'] == '多' else '上'}方\n現價 {ref:,.0f}\n請重新輸入", [["不設"]])
                    return True
            p = open_pos(st, f["kind"], f["side"], f["qty"], f["price"], stop)
            extra = []
            if exposure(st) > cfg.FUT_MAX_EQ + 1e-9:
                extra = ["", f"⚠️ 部位 {exposure(st):g} 口，超過上限 {cfg.FUT_MAX_EQ:g}"]
            done_save(["✅ 已記錄開倉", label(p), "　出場價1 " + (fmt(p["stop"]) if p.get("stop") is not None else "未設")] + stop_note(p), extra)
        return True

    if flow == "fix":
        if step == "what":
            if t == "今日損益歸零":
                f.update(step="sure")
                ask(f"今日已實現 {st['realized']:+,.0f}\n要歸零嗎？\n（部位不會動）", [["確定歸零"]])
            elif t == "改出場價/目標價":                                          # 原本的「目標價/出場價」併到這裡
                if not st["positions"]:
                    finish(notice="目前沒有期貨部位")
                else:
                    FG_S[cid] = {"flow": "stop", "step": "pick"}
                    ask("哪一筆？", [[label(p)] for p in st["positions"]])
            elif t in ("改成本價", "改口數"):
                if not st["positions"]:
                    finish(notice="目前沒有期貨部位")
                else:
                    f.update(step="pick", what="avg" if t == "改成本價" else "qty")
                    ask("哪一筆？", [[label(p)] for p in st["positions"]])
            else:
                ask("請按下面的按鈕", [["改成本價", "改口數"], ["改出場價/目標價", "今日損益歸零"]])
            return True
        if step == "sure":
            if t == "確定歸零":
                st["realized"] = 0.0
                done_save(["✅ 今日已實現 已歸零"])
            else:
                ask("請按下面的按鈕", [["確定歸零"]])
            return True
        if step == "pick":
            p = next((x for x in st["positions"] if label(x) == t), None)
            if p is None:
                ask("請按下面的按鈕", [[label(x)] for x in st["positions"]])
            else:
                f.update(pick=[p["kind"], p["side"]], step="value")
                ask("新的成本價？\n例：44000" if f["what"] == "avg" else f"新的口數？（目前 {p['qty']} 口）\n例：1", [])
            return True
        if step == "value":
            p = find_pos(st, *f["pick"])
            if p is None:
                finish(notice="這筆部位已經不在了")
                return True
            if f["what"] == "avg":
                v = _price(t)
                if v is None:
                    ask("價格看起來不對\n請輸入台指期的點數\n例：44000", [])
                    return True
                p["avg"] = v
            else:
                if not re.fullmatch(r"\d{1,3}", t) or int(t) < 1:
                    ask("請輸入口數（整數）\n例：1", [])
                    return True
                p["qty"] = int(t)
            done_save(["✅ 已修正部位", label(p)])
            return True
        return True

    if flow in ("close", "stop"):
        if step == "pick":
            p = next((x for x in st["positions"] if label(x) == t), None)
            if p is None:
                ask("請按下面的按鈕", [[label(x)] for x in st["positions"]])
            else:
                f.update(pick=[p["kind"], p["side"]], step="qty" if flow == "close" else "which")
                if flow == "close":
                    ask(f"平幾口？（目前 {p['qty']} 口）", [["全部"]])
                else:
                    ask("要設哪一個？\n出場價1 " + (fmt(p["stop"]) if p.get("stop") is not None else "未設") + "\n出場價2 " + (fmt(p["exit2"]["px"]) if p.get("exit2") else "未設") + "\n目標價 " + (fmt(p["target"]) if p.get("target") is not None else "未設") + "\n1R " + (f"{p['risk']:g} 點" if p.get("risk") else "未設"), [["出場價1", "出場價2"], ["目標價", "R 點數"], ["分批目標", "出場階梯"]])
            return True
        p = find_pos(st, *f["pick"])
        if p is None:
            finish(notice="這筆部位已經不在了")
            return True
        if flow == "stop" and step == "which":
            if t == "出場價":
                t = "出場價1"
            if t == "第二出場價":
                t = "出場價2"
            if t not in ("出場價1", "目標價", "R 點數", "分批目標", "出場階梯", "出場價2"):
                ask("請按下面的按鈕", [["出場價1", "出場價2"], ["目標價", "R 點數"], ["分批目標", "出場階梯"]])
                return True
            f.update(which={"出場價1": "stop", "目標價": "target", "R 點數": "risk", "分批目標": "tps", "出場階梯": "ladder", "出場價2": "exit2"}[t], step="stop")
            px = current_price()
            tip = [f"現價 {px:,.0f}"] if px else []
            if f["which"] == "tps":
                ask("分批目標\n" + "\n".join(tip + [f"成本 {fmt(p['avg'])}", f"共 {p['qty']} 口", "格式：價格 口數，用逗號分隔", "例：44500 1, 44700 1", "最後一組可以只寫價格（剩下的全部）"] + (["要清掉就按「清除」"] if p.get("tps") else [])), [["清除"]] if p.get("tps") else [])
            elif f["which"] == "exit2":
                ask("出場價2\n" + "\n".join(tip + [f"成本 {fmt(p['avg'])}", f"共 {p['qty']} 口", "格式：價格 口數", "例：44400 1", "口數可省略（不指定）", "跟出場價各自獨立提醒", "可設在成本任一側"] + (["要清掉就按「清除」"] if p.get("exit2") else [])), [["清除"]] if p.get("exit2") else [])
            elif f["which"] == "ladder":
                ask("出場階梯\n" + "\n".join(tip + [f"成本 {fmt(p['avg'])}", "格式：到價 出場價改到，用逗號分隔", "例：44500 44350, 44700 44500", "到第一個價位，出場價移到 44350"] + (["要清掉就按「清除」"] if p.get("ladder") else [])), [["清除"]] if p.get("ladder") else [])
            elif f["which"] == "stop":
                ask("新的出場價1？\n" + "\n".join(tip + [f"成本 {fmt(p['avg'])}", "可以設在成本價另一側", "（鎖定獲利）"] + _clear_hint(p, "stop")), _clear_kb(p, "stop"))
            elif f["which"] == "risk":
                ask("1R 是幾點？\n" + "\n".join(tip + [f"成本 {fmt(p['avg'])}", "＝開倉時出場價離成本幾點", "會標出 2R、4R 價位", "例：68"]), [])
            else:
                ask("目標價多少？\n" + "\n".join(tip + [f"成本 {fmt(p['avg'])}", "到價會提醒你"] + _clear_hint(p, "target")), _clear_kb(p, "target"))
            return True
        if flow == "stop" and f.get("which") == "exit2":
            if t in ("清除", "不設") and p.get("exit2"):
                p["exit2"] = None
                done_save(["✅ 已清除出場價2", label(p)])
                return True
            parts = t.split()
            if not (1 <= len(parts) <= 2) or not re.fullmatch(r"\d+(\.\d+)?", parts[0]) or (len(parts) == 2 and (not re.fullmatch(r"\d+", parts[1]) or not 0 < int(parts[1]) <= p["qty"])):
                ask(f"格式：價格 口數\n例：44400 1\n口數不能超過 {p['qty']} 口", [["清除"]] if p.get("exit2") else [])
                return True
            px2 = float(parts[0])
            ref = current_price()
            if ref and ((ref <= px2) if p["side"] == "多" else (ref >= px2)):
                ask(f"做{p['side']}的出場價2\n要在現價{'下' if p['side'] == '多' else '上'}方\n現價 {ref:,.0f}\n不然會馬上被打到\n請重新輸入", [["清除"]] if p.get("exit2") else [])
                return True
            p["exit2"] = {"px": px2, "qty": int(parts[1]) if len(parts) == 2 else None}
            done_save(["✅ 已設定出場價2", label(p), "　出場價1 " + (fmt(p["stop"]) if p.get("stop") is not None else "未設"), f"　出場價2 {fmt(px2)}"] + ([f"　　到價出 {parts[1]} 口"] if len(parts) == 2 else []))
            return True
        if flow == "stop" and f.get("which") in ("tps", "ladder"):
            key = f["which"]
            if t in ("清除", "不設"):
                p[key] = None
                done_save([f"✅ 已清除{'分批目標' if key == 'tps' else '出場階梯'}", label(p)])
                return True
            if key == "tps":
                res, err = _parse_tps(t, p)
                if err:
                    ask(err + "\n請重新輸入", [["清除"]] if p.get(key) else [])
                    return True
                p["tps"] = res
                done_save(["✅ 已設定分批目標", label(p)] + [f"　{fmt(x['px'])} 出 {x['qty']} 口" for x in res])
            else:
                res, err = _parse_ladder(t, p)
                if err:
                    ask(err + "\n請重新輸入", [["清除"]] if p.get(key) else [])
                    return True
                p["ladder"] = res
                done_save(["✅ 已設定出場階梯", label(p)] + [f"　到 {fmt(x['at'])} → 出場價 {fmt(x['to'])}" for x in res])
            return True
        if flow == "stop" and f.get("which") == "risk":
            if not re.fullmatch(r"\d{1,4}(\.\d+)?", t) or not (5 <= float(t) <= 3000):
                ask("請輸入點數\n例：68", [])
                return True
            p["risk"] = float(t) if "." in t else int(t)
            mark_passed(p, current_price())
            done_save(["✅ 已設定 R", label(p), f"　1R = {p['risk']:g} 點"] + r_lines(p, current_price())[1:])
            return True
        if flow == "stop" and f.get("which") == "target":
            if t in ("清除", "不設"):
                p["target"] = None
            else:
                v = _price(t)
                if v is None:
                    ask("價格看起來不對\n請輸入目標價" + ("，或按「清除」" if p.get("target") is not None else ""), _clear_kb(p, "target"))
                    return True
                px = current_price()
                if px and ((p["side"] == "多" and v <= px) or (p["side"] == "空" and v >= px)):
                    ask(f"做{p['side']}的目標價\n要在現價{'上' if p['side'] == '多' else '下'}方\n現價 {px:,.0f}\n請重新輸入", _clear_kb(p, "target"))
                    return True
                p["target"] = v
            done_save(["✅ 已更新目標價", label(p), "　目標價 " + (fmt(p["target"]) if p.get("target") is not None else "未設")])
            return True
        if flow == "stop":
            if t in ("清除", "不設"):
                p["stop"] = None
            else:
                v = _price(t)
                if v is None:
                    ask("價格看起來不對\n請輸入出場價1" + ("，或按「清除」" if p.get("stop") is not None else ""), _clear_kb(p, "stop"))
                    return True
                px = current_price()
                if px and ((p["side"] == "多" and v >= px) or (p["side"] == "空" and v <= px)):
                    ask(f"做{p['side']}的出場價1\n要在現價{'下' if p['side'] == '多' else '上'}方\n現價 {px:,.0f}\n不然會馬上被打到\n請重新輸入", _clear_kb(p, "stop"))
                    return True
                p["stop"] = v
                auto_risk(p)
            done_save(["✅ 已更新出場價1", label(p), "　出場價1 " + (fmt(p["stop"]) if p.get("stop") is not None else "未設")] + _e2line(p) + stop_note(p))
            return True
        if step == "qty":                                   # 平倉：幾口
            if t == "全部":
                q = p["qty"]
            elif re.fullmatch(r"\d{1,3}", t) and 1 <= int(t) <= p["qty"]:
                q = int(t)
            else:
                ask(f"請輸入 1～{p['qty']} 的口數\n或按「全部」", [["全部"]])
                return True
            f.update(qty=q, step="price")
            ask("平倉價多少？\n例：44200", [])
        elif step == "price":
            v = _price(t)
            if v is None:
                ask("價格看起來不對\n請輸入台指期的點數\n例：44200", [])
                return True
            name = label(p)
            gain = close_pos(st, p, f["qty"], v)
            done_save(["✅ 已記錄平倉", f"{name}", f"平 {f['qty']} 口 @{fmt(v)}", f"這筆損益 {gain:+,.0f}", f"今日已實現 {st['realized']:+,.0f}"])
        return True

    finish()
    return True


# ───────────── 背景監控（bot_server.py 啟動）─────────────
def check_once(send, sent, now=None):
    """做一次檢查：有部位且開盤才抓報價。回傳這一次送出的提醒數（測試用）"""
    now = now or datetime.now(TZ)
    st = get_state(send=send)
    roll_day(st, now)
    if not st["positions"] or session_of(now) is None:
        return 0
    price = quote(now)
    n = 0
    for key, text, repeat in evaluate(st, price, now):
        if due(sent, key, repeat, time.time()):
            send(text)
            n += 1
            if key.startswith("rhit|"):
                _, kd, sd, kk = key.split("|")
                pp = find_pos(st, kd, sd)
                if pp is not None:
                    pp.setdefault("rdone", []).append(int(kk))
                    try:
                        save_state(st)
                    except Exception:
                        pass
    return n


def loop(send):
    """send(text)：私訊管理者"""
    sent, errs, since, told = {}, 0, None, False
    while True:
        try:
            check_once(send, sent)
            if told:
                try:
                    send("✅ 期貨報價已恢復\n風控提醒恢復正常")
                except Exception:
                    pass
            errs, since, told = 0, None, False
        except Exception as e:
            errs += 1
            since = since or time.time()
            print("期貨監控錯誤：", repr(e)[:160], flush=True)
            if not told and time.time() - since >= 180:           # 連續抓不到超過 3 分鐘：告訴你一次，監控可能失效
                told = True
                m = re.search(r"\b([45]\d\d)\b", str(e))
                why = f"HTTP {m.group(1)}" if m else type(e).__name__
                try:
                    send(f"⚠️ 期貨報價連續抓不到\n原因 {why[:24]}\n風控提醒可能失效\n請自己盯一下部位")
                except Exception:
                    pass
            if re.search(r"\b(403|429|52\d)\b", str(e)):          # 被期交所擋：越等越久（20 秒起，最久 5 分鐘），不要一直敲
                time.sleep(min(300, cfg.FUT_POLL_SEC * 2 ** min(errs, 4)))
        time.sleep(cfg.FUT_POLL_SEC)
