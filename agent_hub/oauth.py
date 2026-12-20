"""OAuth 2.1 for POST /mcp — lets clients that can only do OAuth (Claude の「カスタムコネクタ」) connect.

Off unless HUB_MCP_OAUTH_URL is set (see Hub.__init__). The static bearer tokens (HUB_TOKEN / HUB_MCP_TOKEN)
keep working unchanged; an OAuth access token opens POST /mcp and nothing else, exactly like HUB_MCP_TOKEN.

Shape (MCP authorization spec 2025-11-25 + Claude's connector docs):
  * discovery: RFC 9728 protected-resource metadata + RFC 8414 authorization-server metadata
  * clients: RFC 7591 dynamic registration, public clients only, redirect_uri must be on ALLOWED_REDIRECT_URIS
  * consent: only the owner passes — a one-time passcode minted on the hub (`hubctl oauth-code`, 5 min, single use)
  * authorization code: single use, 2 min, PKCE S256 mandatory
  * tokens: opaque, access 1 h + rotating refresh 30 d, only SHA-256 hashes are stored

Nothing secret (passcode, code, tokens, PKCE values, state) is ever printed or logged.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlsplit

from .store import Store
from .util import dumps, loads, new_id

# Claude の公式の戻り先だけ（claude.com/docs/connectors/building/authentication で確かめた物）。完全一致、ワイルドカードなし。
ALLOWED_REDIRECT_URIS = ("https://claude.ai/api/mcp/auth_callback",)

PASSCODE_TTL = 300          # 合言葉: 5 分
PASSCODE_MAX_FAILS = 5      # 5 回まちがえたら、その合言葉は捨てる
PASSCODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # I O 0 1 は紛らわしいので使わない (32 文字 × 8 = 40 bit)
CODE_TTL = 120              # 認可コード: 2 分
ACCESS_TTL = 3600           # アクセストークン: 1 時間
REFRESH_TTL = 30 * 86400    # 更新トークン: 30 日（使うたびに新しい物に替わり、期限も延びる）
REFRESH_REUSE_GRACE = 30    # 替えた直後の古い更新トークンは断るだけ（同じ客の同時の更新・送り直し）。その後に来たら漏れと見て切る
MAX_CLIENTS = 50
REGISTER_PER_HOUR = 10
MAX_BODY = 16 * 1024
SCOPE = "mcp"

PATH_PRM = "/.well-known/oauth-protected-resource"
PATH_ASM = "/.well-known/oauth-authorization-server"
PATH_AUTHORIZE = "/mcp/oauth/authorize"
PATH_TOKEN = "/mcp/oauth/token"
PATH_REGISTER = "/mcp/oauth/register"

SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_clients (
  client_id TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '',
  redirect_uris TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_grants (
  id TEXT PRIMARY KEY,
  client_id TEXT NOT NULL,
  client_name TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  last_used_at REAL,
  revoked_at REAL,
  access_hash TEXT NOT NULL UNIQUE,
  access_expires REAL NOT NULL,
  refresh_hash TEXT NOT NULL UNIQUE,
  refresh_expires REAL NOT NULL,
  prev_refresh_hash TEXT,
  code_hash TEXT,
  rotated_at REAL,
  resource TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS oauth_grants_prev ON oauth_grants(prev_refresh_hash);
CREATE INDEX IF NOT EXISTS oauth_grants_code ON oauth_grants(code_hash);
"""

Response = tuple[int, dict[str, str], bytes]

_CHALLENGE_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_VERIFIER_RE = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_PAGE_HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
}


class OAuthError(Exception):
    def __init__(self, error: str, description: str = "", status: int = 400):
        super().__init__(error)
        self.error, self.description, self.status = error, description, status


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") if ts else None


def _clean(text: Any, limit: int = 80) -> str:
    """A client-supplied label made safe for logs and lists (printable, single line, short)."""
    return "".join(ch for ch in str(text or "") if ch.isprintable())[:limit].strip()


def _loggable_uri(uri: Any) -> str:
    """scheme://host/path only — a refused redirect URI may carry junk in its query."""
    try:
        u = urlsplit(str(uri))
        return _clean(f"{u.scheme}://{u.hostname or ''}{':' + str(u.port) if u.port else ''}{u.path}", 200)
    except ValueError:
        return "(unparsable)"


def normalize_mcp_url(value: str | None) -> str:
    """The externally visible URL of the MCP endpoint, e.g. https://<host>/mcp. Raises ValueError when unusable."""
    text = (value or "").strip()
    if not text.isascii() or any(ch.isspace() or not ch.isprintable() for ch in text) or "\\" in text:
        raise ValueError("英数字だけ（空白・制御文字なし）の URL にする")
    u = urlsplit(text)
    try:
        u.port      # raises on a port that is not a number in range
    except ValueError:
        raise ValueError("ポート番号がおかしい") from None
    host = u.hostname or ""
    if not (re.fullmatch(r"[0-9A-Fa-f:]+", host) or all(re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                                                       for label in host.split("."))):
        raise ValueError("ホスト名がおかしい")
    local = u.hostname in ("127.0.0.1", "localhost", "::1")
    if u.scheme != "https" and not (u.scheme == "http" and local):
        raise ValueError("https の URL が要る（http は 127.0.0.1 / localhost の試し用だけ）")
    if not u.hostname or u.username is not None or u.password is not None or u.query or u.fragment:
        raise ValueError("ホスト名だけの URL にする（ユーザー名・クエリ・# は付けない）")
    if u.path.rstrip("/") != "/mcp":
        raise ValueError("パスは /mcp にする（例: https://<host>/mcp）")
    return f"{u.scheme}://{u.netloc}/mcp"


class OAuth:
    def __init__(self, store: Store, mcp_url: str, clock: Callable[[], float] = time.time,
                 log: Callable[[str], None] | None = None):
        self.mcp_url = normalize_mcp_url(mcp_url)        # the protected resource (RFC 8707 audience)
        self.issuer = self.mcp_url[: -len("/mcp")]       # authorization server = same origin
        self.store = store
        self.clock = clock
        self._sink = log or (lambda line: print(f"oauth: {line}", flush=True))
        self._lock = threading.RLock()                   # order: self._lock, then store.lock — never the other way
        self._passcode: dict[str, Any] | None = None     # {hash, expires, fails} — memory only
        self._codes: dict[str, dict[str, Any]] = {}      # sha256(code) -> record, until redeemed or expired — memory only
        self._register_times: deque[float] = deque()
        store._conn.executescript(SCHEMA)

    def _log(self, line: str) -> None:
        try:
            self._sink(line)
        except Exception:  # noqa: BLE001 - a closed stdout must never change what OAuth decides
            pass

    # -- routing --------------------------------------------------------------
    def is_public_path(self, path: str) -> bool:
        return path in (PATH_PRM, PATH_PRM + "/mcp", PATH_ASM, PATH_AUTHORIZE, PATH_TOKEN, PATH_REGISTER)

    def www_authenticate(self, invalid_token: bool = False) -> str:
        err = 'error="invalid_token", ' if invalid_token else ""
        return f'Bearer {err}resource_metadata="{self.issuer}{PATH_PRM}/mcp"'

    def handle(self, method: str, path: str, query: dict[str, list[str]], body: bytes) -> Response:
        try:
            if path in (PATH_PRM, PATH_PRM + "/mcp"):
                self._only(method, "GET")
                return self._json_response(self.resource_metadata(), cache=True)
            if path == PATH_ASM:
                self._only(method, "GET")
                return self._json_response(self.server_metadata(), cache=True)
            if path == PATH_REGISTER:
                self._only(method, "POST")
                return self._json_response(self.register(body), 201)
            if path == PATH_TOKEN:
                self._only(method, "POST")
                return self._json_response(self.token(self._form(body)))
            if path == PATH_AUTHORIZE:
                self._only(method, "GET", "POST")
                if method == "GET":
                    return self._authorize(self._single(query), None)
                form = self._form(body)
                return self._authorize(form, form.get("passcode", ""))
            raise OAuthError("not_found", status=404)
        except OAuthError as e:
            headers = {"Allow": e.description} if e.status == 405 else {}
            payload = {"error": e.error}
            if e.description and e.status != 405:
                payload["error_description"] = e.description
            return self._json_response(payload, e.status, extra=headers)

    @staticmethod
    def _only(method: str, *allowed: str) -> None:
        if method not in allowed:
            raise OAuthError("method_not_allowed", ", ".join(allowed), 405)

    @staticmethod
    def _json_response(value: Any, status: int = 200, cache: bool = False, extra: dict[str, str] | None = None) -> Response:
        headers = {"Content-Type": "application/json; charset=utf-8",
                   "Cache-Control": "public, max-age=300" if cache else "no-store", "Pragma": "no-cache"}
        if cache:
            headers.pop("Pragma")
        headers.update(extra or {})
        return status, headers, json.dumps(value, ensure_ascii=False).encode("utf-8")

    @staticmethod
    def _single(multi: dict[str, list[str]]) -> dict[str, str]:
        """OAuth parameters must not repeat (RFC 6749 §3.1)."""
        if any(len(v) != 1 for v in multi.values()):
            raise OAuthError("invalid_request", "a parameter is repeated")
        return {k: v[0] for k, v in multi.items()}

    def _form(self, body: bytes) -> dict[str, str]:
        try:
            return self._single(parse_qs(body.decode("utf-8"), keep_blank_values=True, strict_parsing=bool(body)))
        except (UnicodeDecodeError, ValueError):
            raise OAuthError("invalid_request", "body must be application/x-www-form-urlencoded")

    # -- metadata -------------------------------------------------------------
    def resource_metadata(self) -> dict[str, Any]:
        return {"resource": self.mcp_url, "authorization_servers": [self.issuer],
                "bearer_methods_supported": ["header"], "scopes_supported": [SCOPE],
                "resource_name": "agent-hub"}

    def server_metadata(self) -> dict[str, Any]:
        return {"issuer": self.issuer,
                "authorization_endpoint": self.issuer + PATH_AUTHORIZE,
                "token_endpoint": self.issuer + PATH_TOKEN,
                "registration_endpoint": self.issuer + PATH_REGISTER,
                "response_types_supported": ["code"],
                "response_modes_supported": ["query"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "scopes_supported": [SCOPE]}

    # -- owner passcode ---------------------------------------------------------
    def issue_passcode(self) -> dict[str, Any]:
        """Mint the one-time consent passcode (replaces any earlier one). Called via the write-token API only."""
        code = "".join(secrets.choice(PASSCODE_ALPHABET) for _ in range(8))
        with self._lock:
            self._passcode = {"hash": _sha(code), "expires": self.clock() + PASSCODE_TTL, "fails": 0}
        self._log("合言葉を出した（5 分・1 回きり）")
        return {"passcode": f"{code[:4]}-{code[4:]}", "expires_in": PASSCODE_TTL}

    def _consume_passcode(self, typed: str) -> bool:
        norm = re.sub(r"[^A-Z0-9]", "", (typed or "").upper())
        with self._lock:
            pc = self._passcode
            if pc is None:
                return False
            if self.clock() >= pc["expires"]:
                self._passcode = None
                return False
            if hmac.compare_digest(_sha(norm), pc["hash"]):
                self._passcode = None          # single use
                return True
            pc["fails"] += 1
            fails = pc["fails"]
            if fails >= PASSCODE_MAX_FAILS:
                self._passcode = None
        self._log(f"合言葉が違う（{fails}/{PASSCODE_MAX_FAILS}）" + ("。まちがいが続いたので、その合言葉を捨てた（出し直す）"
                                                                 if fails >= PASSCODE_MAX_FAILS else ""))
        return False

    # -- dynamic client registration (RFC 7591) ------------------------------------
    def register(self, body: bytes) -> dict[str, Any]:
        try:
            meta = json.loads(body.decode("utf-8")) if body else None
        except (ValueError, RecursionError):   # bad UTF-8, bad JSON, absurd numbers, absurd nesting
            meta = None
        if not isinstance(meta, dict):
            raise OAuthError("invalid_client_metadata", "body must be a JSON object")
        uris = meta.get("redirect_uris")
        if not isinstance(uris, list) or not uris or len(uris) > 5 or any(not isinstance(u, str) for u in uris):
            raise OAuthError("invalid_redirect_uri", "redirect_uris is required")
        refused = [u for u in uris if u not in ALLOWED_REDIRECT_URIS]
        if refused:
            self._log("登録を断った（戻り先が Claude の公式の物でない）: " + ", ".join(_loggable_uri(u) for u in refused[:3]))
            raise OAuthError("invalid_redirect_uri", "redirect_uri is not allowed")
        name = _clean(meta.get("client_name"))
        now = self.clock()
        with self._lock:
            while self._register_times and now - self._register_times[0] > 3600:
                self._register_times.popleft()
            if len(self._register_times) >= REGISTER_PER_HOUR:
                raise OAuthError("temporarily_unavailable", "too many registrations; retry later", 429)
            self._register_times.append(now)
            with self.store.lock:
                self._prune(now)
                c = self.store._conn
                if c.execute("SELECT COUNT(*) AS n FROM oauth_clients").fetchone()["n"] >= MAX_CLIENTS:
                    waiting = self._clients_with_codes(now)
                    idle = next((r["client_id"] for r in c.execute(
                        "SELECT client_id FROM oauth_clients WHERE client_id NOT IN "
                        "(SELECT client_id FROM oauth_grants WHERE revoked_at IS NULL AND refresh_expires > ?) "
                        "ORDER BY created_at", (now,)).fetchall() if r["client_id"] not in waiting), None)
                    if idle is None:
                        raise OAuthError("temporarily_unavailable", "client table is full", 429)
                    c.execute("DELETE FROM oauth_clients WHERE client_id=?", (idle,))
                client_id = "hubc_" + secrets.token_urlsafe(16)
                c.execute("INSERT INTO oauth_clients(client_id, name, redirect_uris, created_at) VALUES (?,?,?,?)",
                          (client_id, name, dumps(uris), now))
        self._log(f"客を登録した: {name or '(名前なし)'}")
        return {"client_id": client_id, "client_id_issued_at": int(now), "client_name": name,
                "redirect_uris": uris, "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"], "token_endpoint_auth_method": "none", "scope": SCOPE}

    def _client(self, client_id: str | None) -> dict[str, Any] | None:
        if not client_id:
            return None
        row = self.store._conn.execute("SELECT * FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
        if row is None:
            return None
        return {"client_id": row["client_id"], "name": row["name"], "redirect_uris": loads(row["redirect_uris"], [])}

    def _clients_with_codes(self, now: float) -> set[str]:
        """Clients in the middle of connecting (a code is out and still good). Call with self._lock held."""
        return {r["client_id"] for r in self._codes.values() if now < r["expires"]}

    def _prune(self, now: float) -> None:
        """Drop registrations nobody finished (1 day) and grants dead for 30 days. Call with self._lock held."""
        c = self.store._conn
        c.execute("DELETE FROM oauth_grants WHERE (revoked_at IS NOT NULL AND revoked_at < ?) OR refresh_expires < ?",
                  (now - 30 * 86400, now - 30 * 86400))
        waiting = self._clients_with_codes(now)
        for r in c.execute("SELECT client_id FROM oauth_clients WHERE created_at < ? AND client_id NOT IN "
                           "(SELECT client_id FROM oauth_grants)", (now - 86400,)).fetchall():
            if r["client_id"] not in waiting:
                c.execute("DELETE FROM oauth_clients WHERE client_id=?", (r["client_id"],))

    # -- authorization endpoint ----------------------------------------------------
    def _authorize(self, p: dict[str, str], passcode: str | None) -> Response:
        client = self._client(p.get("client_id"))
        redirect_uri = p.get("redirect_uri") or ""
        # Until client and redirect are both proven, never redirect: answer on our own page.
        if client is None:
            return self._page("この接続は受けられません", "登録されていない相手です。Claude の画面でコネクタを追加し直してください。", status=400)
        if redirect_uri not in client["redirect_uris"] or redirect_uri not in ALLOWED_REDIRECT_URIS:
            self._log("認可を断った（戻り先が違う）: " + _loggable_uri(redirect_uri))
            return self._page("この接続は受けられません", "戻り先のアドレスが、登録された Claude の物と違います。", status=400)
        state = p.get("state")

        def back(error: str, description: str) -> Response:
            args = {"error": error, "error_description": description}
            if state is not None:
                args["state"] = state
            return 302, {"Location": f"{redirect_uri}?{urlencode(args)}", "Cache-Control": "no-store"}, b""

        if p.get("response_type") != "code":
            return back("unsupported_response_type", "response_type must be code")
        if p.get("code_challenge_method") != "S256" or not _CHALLENGE_RE.fullmatch(p.get("code_challenge") or ""):
            return back("invalid_request", "PKCE with code_challenge_method=S256 is required")
        if "resource" in p and p["resource"].rstrip("/") != self.mcp_url:
            return back("invalid_target", "unknown resource")
        if len(state or "") > 2048 or len(p.get("scope") or "") > 512:
            return back("invalid_request", "state or scope is too long")    # the consent form must fit its own POST
        if passcode is None:
            return self._consent(client, p, "")
        if not self._consume_passcode(passcode):
            return self._consent(client, p, "合言葉が違うか、切れています。端末で出し直して、もう一度入れてください。", status=403)
        code = secrets.token_urlsafe(32)
        with self._lock:
            now = self.clock()
            for h in [h for h, r in self._codes.items() if now >= r["expires"]]:
                del self._codes[h]
            if self._client(client["client_id"]) is None:       # gone while the owner was typing
                return self._page("この接続は受けられません", "登録が消えています。Claude の画面でコネクタを追加し直してください。", status=400)
            self._codes[_sha(code)] = {"client_id": client["client_id"], "client_name": client["name"],
                                       "redirect_uri": redirect_uri, "challenge": p["code_challenge"],
                                       "expires": now + CODE_TTL}
        self._log(f"オーナーが許可した: {client['name'] or '(名前なし)'}")
        args = {"code": code}
        if state is not None:
            args["state"] = state
        return 302, {"Location": f"{redirect_uri}?{urlencode(args)}", "Cache-Control": "no-store"}, b""

    def _consent(self, client: dict[str, Any], p: dict[str, str], message: str, status: int = 200) -> Response:
        keep = ("response_type", "client_id", "redirect_uri", "state", "code_challenge", "code_challenge_method",
                "resource", "scope")
        hidden = "".join(f'<input type="hidden" name="{k}" value="{html.escape(p[k], quote=True)}">' for k in keep if k in p)
        back_host = html.escape(urlsplit(p.get("redirect_uri") or "").hostname or "")
        name = html.escape(client["name"] or "(名前なし)")
        msg = f'<p class="err">{html.escape(message)}</p>' if message else ""
        body = f"""<p>次の相手が、このハブ（agent-hub）の MCP を使う許可を求めています。</p>
<table><tr><th>相手が名乗っている名前</th><td>{name}</td></tr>
<tr><th>許可の後の戻り先</th><td>{back_host}</td></tr>
<tr><th>できる事</th><td>ハブの MCP の 12 ツール（エージェントに仕事を頼む・結果を読む）</td></tr></table>
<p>ハブのマシンの端末で <code>hubctl oauth-code</code> を実行して出た合言葉を入れてください（5 分・1 回きり）。</p>
<p class="warn">自分で Claude の画面から始めた接続でなければ、何も入れずにこのページを閉じてください。</p>
{msg}<form method="post" action="{PATH_AUTHORIZE}" autocomplete="off">{hidden}
<input type="password" name="passcode" autocapitalize="characters" autocomplete="off" spellcheck="false" placeholder="XXXX-XXXX" maxlength="20" required autofocus>
<button type="submit">許可する</button></form>"""
        return self._page("agent-hub への接続の許可", body, status=status, raw=True)

    @staticmethod
    def _page(title: str, body: str, status: int = 200, raw: bool = False) -> Response:
        inner = body if raw else f"<p>{html.escape(body)}</p>"
        doc = f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
<title>{html.escape(title)}</title><style>
body{{font-family:system-ui,sans-serif;max-width:34rem;margin:3rem auto;padding:0 1rem;line-height:1.7;color:#1c1c1c;background:#fafafa}}
h1{{font-size:1.25rem}}table{{border-collapse:collapse;margin:1rem 0}}th,td{{text-align:left;padding:.3rem .8rem .3rem 0;vertical-align:top}}
th{{font-weight:600;white-space:nowrap}}code{{background:#eee;padding:.1rem .3rem;border-radius:4px}}
input[name=passcode]{{font-size:1.3rem;letter-spacing:.12em;padding:.5rem;width:12rem}}
button{{font-size:1.05rem;padding:.55rem 1.2rem;margin-left:.5rem}}.err{{color:#b00020;font-weight:600}}.warn{{color:#6b4e00}}
</style></head><body><h1>{html.escape(title)}</h1>{inner}</body></html>"""
        return status, dict(_PAGE_HEADERS), doc.encode("utf-8")

    # -- token endpoint ------------------------------------------------------------
    def token(self, p: dict[str, str]) -> dict[str, Any]:
        grant_type = p.get("grant_type")
        if not grant_type:
            raise OAuthError("invalid_request", "grant_type is required")
        if grant_type == "authorization_code":
            return self._exchange_code(p)
        if grant_type == "refresh_token":
            return self._refresh(p)
        raise OAuthError("unsupported_grant_type", "authorization_code or refresh_token")

    def _exchange_code(self, p: dict[str, str]) -> dict[str, Any]:
        bad = OAuthError("invalid_grant", "authorization code is invalid, expired or already used")
        code_hash = _sha(p.get("code") or "")
        with self._lock:
            now = self.clock()
            rec = self._codes.pop(code_hash, None)      # single use: gone from here whatever happens next
            if rec is None:
                # Not waiting. If it is a code that was already redeemed, it leaked: cut what it produced
                # (RFC 6749 §4.1.2). The hash stays with the grant, so this holds after a restart too.
                with self.store.lock:
                    used = self.store._conn.execute(
                        "SELECT id FROM oauth_grants WHERE code_hash=? AND revoked_at IS NULL", (code_hash,)).fetchone()
                    cut = used is not None and self._revoke(used["id"])
                if cut:
                    self._log(f"使い済みの認可コードがまた来たので、つながりを切った: {used['id']}")
                raise bad
            if now >= rec["expires"]:
                raise bad
            self._check_resource(p)
            if p.get("client_id") != rec["client_id"]:
                raise bad
            if "redirect_uri" in p and p["redirect_uri"] != rec["redirect_uri"]:
                raise bad                       # OAuth 2.1 dropped it from this request; when sent it must match
            verifier = p.get("code_verifier") or ""
            if not _VERIFIER_RE.fullmatch(verifier):
                raise OAuthError("invalid_grant", "code_verifier is required (PKCE)")
            digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
            if not hmac.compare_digest(digest, rec["challenge"]):
                raise OAuthError("invalid_grant", "code_verifier does not match")
            grant_id = new_id("grant")
            access, refresh = self._new_tokens()
            with self.store.lock:
                if self._client(rec["client_id"]) is None:
                    raise bad
                self.store._conn.execute(
                    "INSERT INTO oauth_grants(id, client_id, client_name, created_at, last_used_at, access_hash,"
                    " access_expires, refresh_hash, refresh_expires, code_hash, resource) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (grant_id, rec["client_id"], rec["client_name"], now, None, _sha(access), now + ACCESS_TTL,
                     _sha(refresh), now + REFRESH_TTL, code_hash, self.mcp_url))
                self._prune(now)                # after the insert: this client now has a grant and stays
        self._log(f"つながった: {grant_id}（{rec['client_name'] or '名前なし'}）")
        return self._token_response(access, refresh)

    def _refresh(self, p: dict[str, str]) -> dict[str, Any]:
        bad = OAuthError("invalid_grant", "refresh token is invalid, expired or revoked")
        h = _sha(p.get("refresh_token") or "")
        reused = None
        with self.store.lock:
            now = self.clock()
            c = self.store._conn
            row = c.execute("SELECT * FROM oauth_grants WHERE refresh_hash=?", (h,)).fetchone()
            if row is None:
                old = c.execute("SELECT id, rotated_at FROM oauth_grants WHERE prev_refresh_hash=? AND revoked_at IS NULL",
                                (h,)).fetchone()
                # The token before the current one came back. Right after the rotation it is the same client racing
                # itself or resending: refuse, no more. Later it means someone holds a copy: cut the whole grant.
                if old is not None and now - (old["rotated_at"] or 0.0) > REFRESH_REUSE_GRACE and self._revoke(old["id"]):
                    reused = old["id"]
            elif row["revoked_at"] is not None or now >= row["refresh_expires"] or row["resource"] != self.mcp_url:
                row = None
            if row is None:
                if reused:
                    self._log(f"替えた後の古い更新トークンが来たので、つながりを切った: {reused}")
                raise bad
            self._check_resource(p)
            if "client_id" in p and p["client_id"] != row["client_id"]:
                raise bad                       # a public client may leave it out; a wrong one is refused
            access, refresh = self._new_tokens()
            c.execute("UPDATE oauth_grants SET access_hash=?, access_expires=?, refresh_hash=?, refresh_expires=?,"
                      " prev_refresh_hash=?, rotated_at=?, last_used_at=? WHERE id=?",
                      (_sha(access), now + ACCESS_TTL, _sha(refresh), now + REFRESH_TTL, h, now, now, row["id"]))
        return self._token_response(access, refresh)

    def _check_resource(self, p: dict[str, str]) -> None:
        """After replay detection, before anything is issued: a token is only ever for this resource."""
        if "resource" in p and p["resource"].rstrip("/") != self.mcp_url:
            raise OAuthError("invalid_target", "unknown resource")

    @staticmethod
    def _new_tokens() -> tuple[str, str]:
        return "hubat_" + secrets.token_urlsafe(32), "hubrt_" + secrets.token_urlsafe(32)

    @staticmethod
    def _token_response(access: str, refresh: str) -> dict[str, Any]:
        return {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL,
                "refresh_token": refresh, "scope": SCOPE}

    # -- resource server side --------------------------------------------------------
    def check_access(self, token: str | None) -> bool:
        """True when `token` is a live access token issued for this resource. Only POST /mcp asks."""
        if not token or not token.startswith("hubat_"):
            return False
        h = _sha(token)
        with self.store.lock:               # lookup, decision and bookkeeping are one step
            now = self.clock()
            c = self.store._conn
            row = c.execute("SELECT id, access_expires, revoked_at, last_used_at, resource FROM oauth_grants"
                            " WHERE access_hash=?", (h,)).fetchone()
            if row is None or row["revoked_at"] is not None or now >= row["access_expires"] or row["resource"] != self.mcp_url:
                return False
            if now - (row["last_used_at"] or 0.0) > 60:     # at most one small write a minute per grant
                c.execute("UPDATE oauth_grants SET last_used_at=? WHERE id=?", (now, row["id"]))
            return True

    # -- owner admin (write-token API → hubctl) ----------------------------------------
    def list_grants(self) -> list[dict[str, Any]]:
        now = self.clock()
        rows = self.store._conn.execute("SELECT * FROM oauth_grants ORDER BY created_at DESC").fetchall()
        out = []
        for r in rows:
            state = "revoked" if r["revoked_at"] is not None else ("expired" if now >= r["refresh_expires"] else
                                                                   "active" if r["resource"] == self.mcp_url else "other-url")
            out.append({"id": r["id"], "client": r["client_name"], "status": state, "created_at": _iso(r["created_at"]),
                        "last_used_at": _iso(r["last_used_at"]), "expires_at": _iso(r["refresh_expires"]),
                        "revoked_at": _iso(r["revoked_at"])})
        return out

    def _revoke(self, grant_id: str) -> bool:
        cur = self.store._conn.execute("UPDATE oauth_grants SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                                       (self.clock(), grant_id))
        return cur.rowcount > 0

    def revoke(self, grant_id: str) -> int:
        """Revoke one grant, or every live one with 'all'. Returns how many were cut."""
        if grant_id == "all":
            n = self.store._conn.execute("UPDATE oauth_grants SET revoked_at=? WHERE revoked_at IS NULL",
                                         (self.clock(),)).rowcount
        else:
            n = 1 if self._revoke(grant_id) else 0
        if n:
            self._log(f"つながりを切った: {grant_id}（{n} 件）")
        return n
