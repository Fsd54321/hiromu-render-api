import json, os, time, urllib.request, urllib.error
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

    def do_POST(self):
        secret = os.environ.get("API_SHARED_SECRET", "")
        if not secret or self.headers.get("X-Api-Secret") != secret:
            return self._json(401, {"ok": False, "error": "unauthorized"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return self._json(400, {"ok": False, "error": "bad json"})
        if self.path == "/ai/gemini":
            key = os.environ.get("GEMINI_API_KEY", "")
            if not key:
                return self._json(503, {"ok": False, "error": "GEMINI_API_KEY not set"})
            prompt = str(payload.get("prompt", ""))[:8000]
            if not prompt:
                return self._json(400, {"ok": False, "error": "prompt required"})
            model = payload.get("model", "gemini-3-flash-preview")
            url = ("https://generativelanguage.googleapis.com/v1beta/models/"
                   f"{model}:generateContent")
            req = urllib.request.Request(
                url,
                data=json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode(),
                headers={"Content-Type": "application/json", "x-goog-api-key": key},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    d = json.loads(r.read().decode())
                text = d["candidates"][0]["content"]["parts"][0]["text"]
                return self._json(200, {"ok": True, "model": model, "text": text})
            except urllib.error.HTTPError as e:
                return self._json(502, {"ok": False, "error": f"gemini http {e.code}"})
            except Exception as e:
                return self._json(502, {"ok": False, "error": str(e)})
        return self._json(404, {"ok": False, "error": "not found"})

    def _json(self, code, body):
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
