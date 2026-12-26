import json, os, time, urllib.parse, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

START = time.time()

LIGHTNING_BASE = "https://platform.lightning.ai"
LIGHTNING_TEAMSPACE = "default-project"
LIGHTNING_STUDIO = "hiromu-studio"
LIGHTNING_MACHINE = "cpu-4"  # free CPU machine; never GPU/paid


def _dig(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _lightning_call(token, method, path, body=None):
    req = urllib.request.Request(
        LIGHTNING_BASE + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/json",
                 "Content-Type": "application/json",
                 "User-Agent": "hiromu-render-api/1.0"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode()
    return json.loads(raw) if raw else {}


def lightning_ensure(check_only=False):
    key = os.environ.get("LIGHTNING_API_KEY", "").strip()
    if not key:
        return 503, {"ok": False, "error": "LIGHTNING_API_KEY not set"}
    # Service-account key exchange: key goes in the form body (SDK behaviour).
    form = urllib.parse.urlencode(
        {"grant_type": "client_credentials", "client_secret": key}).encode()
    req = urllib.request.Request(
        LIGHTNING_BASE + "/oidc/token", data=form, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json",
                 "User-Agent": "hiromu-render-api/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            token = json.loads(r.read().decode()).get("access_token", "")
    except urllib.error.HTTPError as e:
        return 502, {"ok": False, "error": f"lightning token http {e.code}"}
    if not token:
        return 502, {"ok": False, "error": "lightning token missing"}
    try:
        memberships = _lightning_call(
            token, "GET", "/v1/memberships?filter_by_user_id=true")
        project_id = None
        for m in memberships.get("memberships", []):
            if LIGHTNING_TEAMSPACE in (m.get("name"), m.get("display_name"),
                                       m.get("displayName")):
                project_id = m.get("project_id") or m.get("projectId")
                break
        if not project_id:
            return 502, {"ok": False, "error": "teamspace not found"}
        q = urllib.parse.urlencode({"name": LIGHTNING_STUDIO})
        listing = _lightning_call(
            token, "GET", f"/v1/projects/{project_id}/cloudspaces?{q}")
        studio = None
        for s in listing.get("cloudspaces", []):
            if s.get("name") == LIGHTNING_STUDIO:
                studio = s
                break
        if not studio:
            return 502, {"ok": False, "error": "studio not found"}
        phase = (_dig(studio, "code_status", "in_use", "phase")
                 or _dig(studio, "codeStatus", "inUse", "phase") or "")
        machine = (_dig(studio, "code_status", "in_use", "compute_config", "name")
                   or _dig(studio, "codeStatus", "inUse", "computeConfig", "name"))
        result = {"ok": True, "studio": LIGHTNING_STUDIO,
                  "phase": phase or "UNKNOWN", "machine": machine}
        if phase in ("CLOUD_SPACE_INSTANCE_STATE_RUNNING",
                     "CLOUD_SPACE_INSTANCE_STATE_PENDING",
                     "CLOUD_SPACE_INSTANCE_STATE_IMAGE_BUILDING",
                     "CLOUD_SPACE_INSTANCE_STATE_UNSPECIFIED",
                     "CLOUD_SPACE_INSTANCE_STATE_STOPPING"):
            result["action"] = "none"
            return 200, result
        if check_only:
            result["action"] = "check-only"
            return 200, result
        # Stopped / failed / unknown-empty: start on the free CPU machine only.
        _lightning_call(
            token, "POST",
            f"/v1/projects/{project_id}/cloudspaces/{studio['id']}/start",
            body={"compute_config": {"name": LIGHTNING_MACHINE, "spot": False}})
        result["action"] = "started"
        result["machine"] = LIGHTNING_MACHINE
        return 200, result
    except urllib.error.HTTPError as e:
        return 502, {"ok": False, "error": f"lightning api http {e.code}"}
    except Exception as e:
        return 502, {"ok": False, "error": str(e)[:200]}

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
        if self.path == "/lightning/ensure":
            code, body = lightning_ensure(
                check_only=bool(payload.get("check_only")))
            return self._json(code, body)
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
