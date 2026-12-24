"""期交所連線測試（暫時用，測完可刪）。不需要任何金鑰、不發 Telegram。"""
import json
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

URL = "https://mis.taifex.com.tw/futures/api/getQuoteList"
BODY = json.dumps({"MarketType": "1", "SymbolType": "F", "KindID": "1", "CID": "TXF", "ExpireMonth": "",
                   "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"}).encode()
HEAD = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
ROUNDS, WAIT = 900, 20                       # 約 5 小時後自己停，免得吃掉免費時數


class Ok(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    do_HEAD = do_GET

    def log_message(self, *a):
        pass


def status(url, data=None, headers=None):
    try:
        req = urllib.request.Request(url, data=data, headers=headers or {})
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
            return r.status
    except Exception as e:
        return getattr(e, "code", None) or type(e).__name__


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), Ok)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    me = os.environ.get("RENDER_EXTERNAL_URL")
    ok = ng = 0
    for _ in range(ROUNDS):
        c = status(URL, BODY, HEAD)
        ok, ng = (ok + 1, ng) if c == 200 else (ok, ng + 1)
        print(f"TEST {c} 成功 {ok} 失敗 {ng}", flush=True)
        if me:
            status(me)                       # 敲自己一下，測試期間不要睡著
        time.sleep(WAIT)
    print("TEST 結束", flush=True)
    while True:                              # 不再敲自己，約 15 分鐘後 Render 會讓它睡著
        time.sleep(3600)


if __name__ == "__main__":
    main()
