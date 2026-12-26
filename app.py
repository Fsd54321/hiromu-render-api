import json, os, time, urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

START = time.time()

def btc_price():
    req = urllib.request.Request(
        "https://api.exchange.coinbase.com/products/BTC-USD/ticker",
        headers={"User-Agent": "hiromu-render-api/1.0"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read().decode())
    return {"price_usd": float(d["price"]), "time": d.get("time")}

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            if self.path in ("/", "/health"):
                body = {"ok": True, "service": "hiromu-render-api",
                        "uptime_sec": round(time.time() - START, 1)}
            elif self.path == "/btc":
                body = {"ok": True, **btc_price()}
            else:
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": false, "error": "not found"}')
                return
            code = 200
        except Exception as e:
            body, code = {"ok": False, "error": str(e)}, 502
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), H).serve_forever()
