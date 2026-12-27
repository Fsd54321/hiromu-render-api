import base64, hashlib, hmac, html, json, os, time, urllib.parse, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

START = time.time()

LIGHTNING_BASE = "https://platform.lightning.ai"
LIGHTNING_TEAMSPACE = "default-project"
LIGHTNING_STUDIO = "hiromu-studio"
LIGHTNING_FALLBACK_STUDIO = "muse-studio"  # owned by the service account
LIGHTNING_MACHINE = "cpu-4"  # free CPU machine; never GPU/paid


def _dig(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _lightning_call(auth, method, path, body=None):
    req = urllib.request.Request(
        LIGHTNING_BASE + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": auth,
                 "Accept": "application/json",
                 "Content-Type": "application/json",
                 "User-Agent": "hiromu-render-api/1.0"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode()
    return json.loads(raw) if raw else {}


def _api_error_detail(e, secrets=()):
    """Extract status + API message from an HTTPError, never echoing secrets."""
    detail = {"http_status": e.code}
    try:
        raw = e.read().decode(errors="replace")[:2000]
    except Exception:
        raw = ""
    for s in secrets:
        if s:
            raw = raw.replace(s, "[redacted]")
    msg = ""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            msg = str(parsed.get("message") or parsed.get("error")
                      or parsed.get("detail") or "")
            if parsed.get("code") is not None:
                detail["api_code"] = parsed.get("code")
    except Exception:
        pass
    detail["api_message"] = (msg or raw)[:300]
    return detail


def _key_diag(key, user_id):
    """Shape-only diagnostics: category + length, never the value."""
    def cat(v):
        if not v:
            return "empty"
        if v.startswith("lit_sa_"):
            return "lit_sa"
        if v.startswith("lit_"):
            return "lit_other"
        parts = v.split("-")
        if len(parts) == 5 and all(len(x) in (8, 4, 4, 4, 12) for x in parts):
            return "uuid_like"
        return "other"
    return {"key_category": cat(key), "key_length": len(key),
            "key_has_space": any(c.isspace() for c in key),
            "key_has_quote": bool(key) and key[0] in (chr(34), chr(39)),
            "user_id_category": cat(user_id), "user_id_length": len(user_id)}


_RUNNING_PHASES = (
    "CLOUD_SPACE_INSTANCE_STATE_RUNNING",
    "CLOUD_SPACE_INSTANCE_STATE_PENDING",
    "CLOUD_SPACE_INSTANCE_STATE_IMAGE_BUILDING",
    "CLOUD_SPACE_INSTANCE_STATE_UNSPECIFIED",
    "CLOUD_SPACE_INSTANCE_STATE_STOPPING",
)


def _studio_phase(studio):
    return (_dig(studio, "code_status", "in_use", "phase")
            or _dig(studio, "codeStatus", "inUse", "phase") or "")


def _find_studio(auth, project_id, name):
    q = urllib.parse.urlencode({"name": name})
    listing = _lightning_call(
        auth, "GET", f"/v1/projects/{project_id}/cloudspaces?{q}")
    for s in listing.get("cloudspaces", []):
        if s.get("name") == name:
            return s
    return None


def _start_studio(auth, project_id, studio_id):
    # Free CPU only; never GPU/paid.
    return _lightning_call(
        auth, "POST",
        f"/v1/projects/{project_id}/cloudspaces/{studio_id}/start",
        body={"compute_config": {"name": LIGHTNING_MACHINE, "spot": False}})


def _ensure_sa_studio(auth, project_id, mode, diag, attempts, secrets):
    """Fallback when the user's private Studio rejects the SA (403).

    Use (or create) a Studio owned by the service account itself in the
    same teamspace, then start it on the free cpu-4 machine.
    Create payload mirrors lightning_sdk Studio.create:
    POST /v1/projects/{project_id}/cloudspaces
    {name, display_name, seed_files}.
    """
    name = LIGHTNING_FALLBACK_STUDIO
    step = "list_fallback_studio"
    try:
        studio = _find_studio(auth, project_id, name)
        attempts.append({"mode": mode, "step": step, "http_status": 200,
                         "found": bool(studio)})
        created = False
        if not studio:
            step = "create_fallback_studio"
            resp = _lightning_call(
                auth, "POST", f"/v1/projects/{project_id}/cloudspaces",
                body={"name": name, "display_name": name,
                      "seed_files": [{"path": "main.py",
                                      "contents": "print('Hello, Lightning World!')\n"}]})
            attempts.append({"mode": mode, "step": step, "http_status": 200})
            created = True
            studio = resp.get("cloudspace") or resp.get("cloud_space") or resp
            if not studio.get("id"):
                studio = _find_studio(auth, project_id, name) or {}
        studio_id = studio.get("id")
        if not studio_id:
            return 502, {"ok": False, "step": step, "auth_mode": mode,
                         "error": "fallback studio id missing",
                         "fallback_studio": name,
                         "diag": diag, "attempts": attempts}
        phase = _studio_phase(studio)
        result = {"ok": True, "studio": name, "fallback": True,
                  "created": created, "phase": phase or "UNKNOWN",
                  "machine": LIGHTNING_MACHINE, "auth_mode": mode,
                  "diag": diag, "attempts": attempts}
        if phase in _RUNNING_PHASES and not created:
            result["action"] = "none"
            return 200, result
        step = "start_fallback_studio"
        try:
            _start_studio(auth, project_id, studio_id)
            attempts.append({"mode": mode, "step": step, "http_status": 200})
        except urllib.error.HTTPError as e:
            attempts.append({"mode": mode, "step": step,
                             "http_status": e.code})
            # A freshly created Studio may already be starting; re-check
            # phase before declaring failure.
            again = _find_studio(auth, project_id, name) or {}
            if _studio_phase(again) in _RUNNING_PHASES:
                result["phase"] = _studio_phase(again)
                result["action"] = "created" if created else "none"
                return 200, result
            raise
        result["action"] = "created-started" if created else "started"
        return 200, result
    except urllib.error.HTTPError as e:
        attempts.append({"mode": mode, "step": step, "http_status": e.code})
        return 502, {"ok": False, "step": step, "auth_mode": mode,
                     "error": f"lightning api http {e.code}",
                     "fallback_studio": name,
                     **_api_error_detail(e, secrets=secrets),
                     "diag": diag, "attempts": attempts}


B2_BUCKET = "hiromu-muse-backup"
LIGHTNING_TOKEN_FILE = "lightning-refresh.json"


def _b2_call(url, token, body):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": token,
                 "Content-Type": "application/json",
                 "User-Agent": "hiromu-render-api/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def _b2_authorize():
    """Return (api_url, download_url, token, account_id, storage) or None."""
    key_id = os.environ.get("B2_KEY_ID", "").strip()
    app_key = os.environ.get("B2_APP_KEY", "").strip()
    if not key_id or not app_key:
        return None
    basic = base64.b64encode(f"{key_id}:{app_key}".encode()).decode()
    req = urllib.request.Request(
        "https://api.backblazeb2.com/b2api/v3/b2_authorize_account",
        headers={"Authorization": f"Basic {basic}",
                 "Accept": "application/json",
                 "User-Agent": "hiromu-render-api/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        auth = json.loads(r.read().decode())
    storage = _dig(auth, "apiInfo", "storageApi") or {}
    api_url = storage.get("apiUrl") or auth.get("apiUrl")
    download_url = storage.get("downloadUrl") or auth.get("downloadUrl")
    token = auth.get("authorizationToken", "")
    if not api_url or not token:
        return None
    return api_url, download_url, token, auth.get("accountId", ""), storage


def _b2_bucket_id(api_url, token, account_id, storage):
    for b in (storage.get("allowed") or {}).get("buckets") or []:
        if b.get("name") == B2_BUCKET:
            return b.get("id")
    listing = _b2_call(f"{api_url}/b2api/v3/b2_list_buckets", token,
                       {"accountId": account_id, "bucketName": B2_BUCKET})
    for b in listing.get("buckets", []):
        if b.get("bucketName") == B2_BUCKET:
            return b.get("bucketId")
    return None


def _b2_upload(name, content):
    """Upload bytes to the private bucket. Returns True on success."""
    ctx = _b2_authorize()
    if not ctx:
        return False
    api_url, _dl, token, account_id, storage = ctx
    bucket_id = _b2_bucket_id(api_url, token, account_id, storage)
    if not bucket_id:
        return False
    up = _b2_call(f"{api_url}/b2api/v3/b2_get_upload_url", token,
                  {"bucketId": bucket_id})
    req = urllib.request.Request(
        up["uploadUrl"], data=content, method="POST",
        headers={"Authorization": up["authorizationToken"],
                 "X-Bz-File-Name": urllib.parse.quote(name),
                 "Content-Type": "application/json",
                 "X-Bz-Content-Sha1": hashlib.sha1(content).hexdigest(),
                 "User-Agent": "hiromu-render-api/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        json.loads(r.read().decode())
    return True


def _b2_download(name):
    """Download bytes from the private bucket, or None if absent."""
    ctx = _b2_authorize()
    if not ctx:
        return None
    _api, download_url, token, _acct, _storage = ctx
    if not download_url:
        return None
    url = (f"{download_url}/file/{B2_BUCKET}/"
           f"{urllib.parse.quote(name)}")
    req = urllib.request.Request(
        url, headers={"Authorization": token,
                      "User-Agent": "hiromu-render-api/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def _save_lightning_token(refresh_token, access_token=""):
    payload = {"saved_at": int(time.time())}
    if refresh_token:
        payload["refresh_token"] = refresh_token
    if access_token:
        payload["access_token"] = access_token
    return _b2_upload(LIGHTNING_TOKEN_FILE,
                      json.dumps(payload).encode())


def _load_lightning_token():
    """Return (refresh_token, access_token) from B2, ('', '') if none."""
    try:
        raw = _b2_download(LIGHTNING_TOKEN_FILE)
        if not raw:
            return "", ""
        d = json.loads(raw.decode())
        return (str(d.get("refresh_token") or ""),
                str(d.get("access_token") or ""))
    except Exception:
        return "", ""


def lightning_exchange(code):
    """Exchange a 1-minute CLI approval code for tokens; save to B2.

    Returns (status, body) with success/failure + HTTP status only;
    token values never appear in the response.
    """
    verifier = os.environ.get("LIGHTNING_PKCE_VERIFIER", "").strip()
    if not verifier:
        return 503, {"ok": False, "error": "LIGHTNING_PKCE_VERIFIER not set"}
    if not code:
        return 400, {"ok": False, "error": "code required"}
    form = urllib.parse.urlencode(
        {"grant_type": "authorization_code", "code": code, "storage": "file",
         "code_verifier": verifier, "client_id": "lightning-cli",
         "redirect_uri": "https://platform.lightning.ai/cli-login"}).encode()
    req = urllib.request.Request(
        LIGHTNING_BASE + "/oidc/token", data=form, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json",
                 "User-Agent": "hiromu-render-api/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status = r.status
            d = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return 502, {"ok": False, "step": "exchange",
                     **_api_error_detail(e, secrets=(code, verifier))}
    except Exception as e:
        return 502, {"ok": False, "step": "exchange",
                     "error": type(e).__name__}
    refresh_token = str(d.get("refresh_token") or "")
    access_token = str(d.get("access_token") or "")
    if not refresh_token and not access_token:
        return 502, {"ok": False, "step": "exchange",
                     "http_status": status,
                     "error": "no token in response"}
    try:
        saved = _save_lightning_token(refresh_token, access_token)
    except Exception as e:
        return 502, {"ok": False, "step": "save",
                     "http_status": status, "error": type(e).__name__}
    if not saved:
        return 502, {"ok": False, "step": "save", "http_status": status,
                     "error": "b2 save failed"}
    return 200, {"ok": True, "http_status": status,
                 "saved": LIGHTNING_TOKEN_FILE,
                 "has_refresh_token": bool(refresh_token)}


def _exchange_refresh_token(refresh, attempts, source):
    """One refresh exchange. Return (body, invalid_grant)."""
    form = urllib.parse.urlencode(
        {"grant_type": "refresh_token", "refresh_token": refresh,
         "client_id": "lightning-cli", "storage": "file"}).encode()
    req = urllib.request.Request(
        LIGHTNING_BASE + "/oidc/token", data=form, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json",
                 "User-Agent": "hiromu-render-api/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.loads(r.read().decode())
            attempts.append({"mode": "user-refresh", "step": "token",
                             "source": source, "http_status": r.status})
            return body, False
    except urllib.error.HTTPError as e:
        detail = _api_error_detail(e, secrets=(refresh,))
        attempts.append({"mode": "user-refresh", "step": "token",
                         "source": source, **detail})
        return None, "invalid_grant" in str(detail.get("api_message", ""))
    except Exception as e:
        attempts.append({"mode": "user-refresh", "step": "token",
                         "source": source, "error": type(e).__name__})
        return None, False


def _user_refresh_candidate(attempts, diag):
    """Exchange the personal refresh token; return candidate or None.

    Refresh tokens are single-use with rotation: every exchange
    invalidates the previous token. Call this only when a start is
    actually required, never for check_only / already-running.
    storage=file is required. B2 (rotated) token first; if it is
    invalid_grant (dead rotation), fall back to the env seed token
    (a fresh re-approval lands there). Success saves rotation to B2.
    """
    b2_refresh, stored_access = _load_lightning_token()
    env_refresh = os.environ.get(
        "LIGHTNING_REFRESH_TOKEN", "").strip().strip(
            chr(34) + chr(39)).strip()
    sources = []
    if b2_refresh:
        sources.append(("b2", b2_refresh))
    if env_refresh and env_refresh != b2_refresh:
        sources.append(("env", env_refresh))
    diag["refresh_source"] = sources[0][0] if sources else (
        "b2" if stored_access else "none")
    diag["refresh_token_set"] = bool(sources)
    diag["refresh_token_length"] = len(sources[0][1]) if sources else 0
    if not sources:
        if stored_access:
            return ("user-access", f"Bearer {stored_access}", stored_access)
        return None
    body = None
    for source, refresh in sources:
        body, invalid_grant = _exchange_refresh_token(
            refresh, attempts, source)
        if body is not None:
            diag["refresh_source"] = source
            diag["refresh_token_length"] = len(refresh)
            break
        if not invalid_grant:
            return None
        # Dead token: try the next source (env seed after re-approval).
    if body is None:
        return None
    token = body.get("access_token", "")
    new_refresh = str(body.get("refresh_token") or "")
    if new_refresh:
        # Rotation: persist before using, and verify by re-reading B2.
        saved = False
        for _ in range(2):
            try:
                if _save_lightning_token(new_refresh, token):
                    back, _acc = _load_lightning_token()
                    saved = (back == new_refresh)
                    if saved:
                        break
            except Exception:
                saved = False
        attempts.append({"mode": "user-refresh", "step": "save_rotated",
                         "saved": saved})
        if not saved:
            diag["rotation_save_failed"] = True
    if token:
        return ("user-refresh", f"Bearer {token}", token)
    return None

def lightning_ensure(check_only=False):
    raw_key = os.environ.get("LIGHTNING_API_KEY", "")
    key = raw_key.strip().strip(chr(34) + chr(39)).strip()
    user_id = os.environ.get("LIGHTNING_USER_ID", "").strip()
    diag = _key_diag(key, user_id)
    diag["key_had_outer_space"] = raw_key != raw_key.strip()
    attempts = []
    # SA key first: it can read state. The personal refresh token is
    # single-use/rotating, so exchange it ONLY when a start is needed
    # and SA cannot do it (private Studio 403). check_only and
    # already-running must never consume it.
    candidates = []
    if key:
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
                attempts.append({"mode": "sa-token", "step": "token",
                                 "http_status": r.status})
            if token:
                candidates.append(("sa-token", f"Bearer {token}", token))
        except urllib.error.HTTPError as e:
            attempts.append({"mode": "sa-token", "step": "token",
                             "http_status": e.code,
                             **_api_error_detail(e, secrets=(key,))})
        except Exception as e:
            attempts.append({"mode": "sa-token", "step": "token",
                             "error": type(e).__name__})
        if user_id:
            basic = base64.b64encode(f"{user_id}:{key}".encode()).decode()
            candidates.append(("basic", f"Basic {basic}", key))
        candidates.append(("bearer", f"Bearer {key}", key))
    user_tried = False
    if not candidates and not check_only:
        user_tried = True
        cand = _user_refresh_candidate(attempts, diag)
        if cand:
            candidates.append(cand)
    last_err = None
    idx = 0
    while idx < len(candidates):
        mode, auth, secret = candidates[idx]
        idx += 1
        step = "memberships"
        try:
            try:
                memberships = _lightning_call(auth, "GET", "/v1/memberships")
                attempts.append({"mode": mode, "step": step, "http_status": 200})
            except urllib.error.HTTPError as e1:
                attempts.append({"mode": mode, "step": step,
                                 "http_status": e1.code})
                memberships = _lightning_call(
                    auth, "GET", "/v1/memberships?filter_by_user_id=true")
                attempts.append({"mode": mode, "step": "memberships_filtered",
                                 "http_status": 200})
            project_id = None
            teamspace_role = None
            for m in memberships.get("memberships", []):
                if LIGHTNING_TEAMSPACE in (m.get("name"), m.get("display_name"),
                                           m.get("displayName")):
                    project_id = m.get("project_id") or m.get("projectId")
                    teamspace_role = (m.get("role") or m.get("teamspace_role")
                                      or m.get("teamspaceRole"))
                    break
            if not project_id:
                names = [m.get("name") for m in memberships.get("memberships", [])]
                return 502, {"ok": False, "step": step, "auth_mode": mode,
                             "error": "teamspace not found",
                             "membership_names": names[:20],
                             "diag": diag, "attempts": attempts}
            step = "list_studio"
            q = urllib.parse.urlencode({"name": LIGHTNING_STUDIO})
            listing = _lightning_call(
                auth, "GET", f"/v1/projects/{project_id}/cloudspaces?{q}")
            studio = None
            for s in listing.get("cloudspaces", []):
                if s.get("name") == LIGHTNING_STUDIO:
                    studio = s
                    break
            if not studio:
                return 502, {"ok": False, "step": step, "auth_mode": mode,
                             "error": "studio not found",
                             "diag": diag, "attempts": attempts}
            phase = (_dig(studio, "code_status", "in_use", "phase")
                     or _dig(studio, "codeStatus", "inUse", "phase") or "")
            machine = (_dig(studio, "code_status", "in_use", "compute_config", "name")
                       or _dig(studio, "codeStatus", "inUse", "computeConfig", "name"))
            result = {"ok": True, "studio": LIGHTNING_STUDIO,
                      "phase": phase or "UNKNOWN", "machine": machine,
                      "auth_mode": mode,
                      "teamspace_role": teamspace_role,
                      "has_code_status": bool(studio.get("code_status")
                                              or studio.get("codeStatus")),
                      "diag": diag, "attempts": attempts}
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
            step = "start_studio"
            try:
                _start_studio(auth, project_id, studio["id"])
            except urllib.error.HTTPError as e:
                attempts.append({"mode": mode, "step": step,
                                 "http_status": e.code})
                if e.code != 403:
                    raise
                if mode != "user-refresh" and not user_tried:
                    # Private Studio: only the user's own token can
                    # start it. Exchange refresh now (start required).
                    user_tried = True
                    cand = _user_refresh_candidate(attempts, diag)
                    if cand:
                        # user token next; drop legacy SA fallbacks
                        candidates = candidates[:idx] + [cand]
                        continue
                    return 502, {"ok": False, "step": "token",
                                 "auth_mode": "user-refresh",
                                 "error": "refresh exchange failed",
                                 "diag": diag, "attempts": attempts}
                return _ensure_sa_studio(auth, project_id, mode, diag,
                                         attempts, secrets=(key, secret))
            result["action"] = "started"
            result["machine"] = LIGHTNING_MACHINE
            return 200, result
        except urllib.error.HTTPError as e:
            attempts.append({"mode": mode, "step": step, "http_status": e.code})
            last_err = (502, {"ok": False, "step": step, "auth_mode": mode,
                              "error": f"lightning api http {e.code}",
                              **_api_error_detail(e, secrets=(key, secret)),
                              "diag": diag, "attempts": attempts})
            if e.code in (401, 403) and step == "memberships":
                continue
            return last_err
        except Exception as e:
            return 502, {"ok": False, "step": step, "auth_mode": mode,
                         "error": str(e)[:200],
                         "diag": diag, "attempts": attempts}
    if last_err is None:
        return 502, {"ok": False, "step": "token",
                     "error": "no auth candidate succeeded",
                     "diag": diag, "attempts": attempts}
    return last_err

def b2_test():
    key_id = os.environ.get("B2_KEY_ID", "").strip()
    app_key = os.environ.get("B2_APP_KEY", "").strip()
    if not key_id or not app_key:
        return 503, {"ok": False, "configured": False,
                     "error": "B2_KEY_ID/B2_APP_KEY not set"}
    basic = base64.b64encode(f"{key_id}:{app_key}".encode()).decode()
    req = urllib.request.Request(
        "https://api.backblazeb2.com/b2api/v3/b2_authorize_account",
        headers={"Authorization": f"Basic {basic}",
                 "Accept": "application/json",
                 "User-Agent": "hiromu-render-api/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            auth = json.loads(r.read().decode())
        storage = _dig(auth, "apiInfo", "storageApi") or {}
        api_url = storage.get("apiUrl") or auth.get("apiUrl")
        token = auth.get("authorizationToken", "")
        account_id = auth.get("accountId", "")
        if not api_url or not token:
            return 502, {"ok": False, "configured": True,
                         "error": "b2 authorize incomplete"}
        bucket_id = None
        for b in (storage.get("allowed") or {}).get("buckets") or []:
            if b.get("name") == B2_BUCKET:
                bucket_id = b.get("id")
                break
        if not bucket_id:
            listing = _b2_call(
                f"{api_url}/b2api/v3/b2_list_buckets", token,
                {"accountId": account_id, "bucketName": B2_BUCKET})
            for b in listing.get("buckets", []):
                if b.get("bucketName") == B2_BUCKET:
                    bucket_id = b.get("bucketId")
                    break
        if not bucket_id:
            return 502, {"ok": False, "configured": True,
                         "error": "bucket not found"}
        up = _b2_call(f"{api_url}/b2api/v3/b2_get_upload_url", token,
                      {"bucketId": bucket_id})
        content = f"muse b2 test {int(time.time())}\n".encode()
        req = urllib.request.Request(
            up["uploadUrl"], data=content, method="POST",
            headers={"Authorization": up["authorizationToken"],
                     "X-Bz-File-Name": "muse-test.txt",
                     "Content-Type": "text/plain",
                     "X-Bz-Content-Sha1": hashlib.sha1(content).hexdigest(),
                     "User-Agent": "hiromu-render-api/1.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            f = json.loads(r.read().decode())
        return 200, {"ok": True, "configured": True, "bucket": B2_BUCKET,
                     "fileName": f.get("fileName"), "fileId": f.get("fileId"),
                     "contentLength": f.get("contentLength")}
    except urllib.error.HTTPError as e:
        return 502, {"ok": False, "configured": True,
                     "error": f"b2 http {e.code}"}
    except Exception as e:
        return 502, {"ok": False, "configured": True,
                     "error": str(e)[:200]}


def btc_price():
    req = urllib.request.Request(
        "https://api.exchange.coinbase.com/products/BTC-USD/ticker",
        headers={"User-Agent": "hiromu-render-api/1.0"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read().decode())
    return {"price_usd": float(d["price"]), "time": d.get("time")}

class H(BaseHTTPRequestHandler):
    def do_HEAD(self):
        # UptimeRobot probes with HEAD; BaseHTTPRequestHandler would 501.
        if self.path in ("/", "/health"):
            body = json.dumps(
                {"ok": True, "service": "hiromu-render-api",
                 "uptime_sec": round(time.time() - START, 1)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
        else:
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "0")
            self.end_headers()

    def _secret_ok(self, given):
        secret = os.environ.get("API_SHARED_SECRET", "")
        return bool(secret) and hmac.compare_digest(given or "", secret)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/lightning/code-form":
            qs = urllib.parse.parse_qs(parsed.query)
            secret = (qs.get("secret") or [""])[0]
            if not self._secret_ok(secret):
                return self._json(403, {"ok": False, "error": "forbidden"})
            page = (
                "<!doctype html><html lang=\"ja\"><head><meta charset=\"utf-8\">"
                "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                "<title>Lightning code</title></head><body>"
                "<h1>Lightning承認コード</h1>"
                "<p>承認画面のコードを貼って送信してください（有効1分）。</p>"
                "<form method=\"POST\" action=\"/lightning/exchange\">"
                f"<input type=\"hidden\" name=\"secret\" value=\"{html.escape(secret, quote=True)}\">"
                "<label>Code <input name=\"code\" autocomplete=\"off\" "
                "autocapitalize=\"off\" spellcheck=\"false\" size=\"48\" required></label>"
                "<button type=\"submit\">送信</button></form></body></html>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(page)
            return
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
        if urllib.parse.urlparse(self.path).path == "/lightning/exchange":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                form = urllib.parse.parse_qs(
                    self.rfile.read(length).decode(errors="replace"))
            except Exception:
                return self._json(400, {"ok": False, "error": "bad form"})
            if not self._secret_ok((form.get("secret") or [""])[0]):
                return self._json(403, {"ok": False, "error": "forbidden"})
            code = (form.get("code") or [""])[0].strip()
            status, body = lightning_exchange(code)
            return self._json(status, body)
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
        if self.path == "/b2/test":
            code, body = b2_test()
            return self._json(code, body)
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
