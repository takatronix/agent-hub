import base64
import contextlib
import hashlib
import io
import json
import re
import secrets
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from agent_hub import cli, oauth
from agent_hub.server import Hub, make_server
from agent_hub.store import Store

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
MCP_URL = "http://127.0.0.1/mcp"


class _Base(unittest.TestCase):
    oauth_url = MCP_URL
    token = "write-tok"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.sqlite3")
        with contextlib.redirect_stdout(io.StringIO()) as self.boot_out:
            self.hub = Hub(self.store, token=self.token, read_token="read-tok", reaper=False, scheduler=False,
                           mcp_token="mcp-tok", mcp_max_wait=1.0, mcp_oauth_url=self.oauth_url)
        self.srv = make_server("127.0.0.1", 0, self.hub)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.store.heartbeat("fake-x", "fake", "h", "idle", None, None)
        self.now = 1_800_000_000.0
        self.logs = []
        if self.hub.oauth is not None:
            self.hub.oauth.clock = lambda: self.now
            self.hub.oauth._log = self.logs.append

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    # -- http helpers ---------------------------------------------------------
    def http(self, method, path, body=b"", headers=None, token=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=15)
        h = {"Content-Length": str(len(body))}
        h.update(headers or {})
        if token:
            h["Authorization"] = f"Bearer {token}"
        conn.request(method, path, body, h)
        r = conn.getresponse()
        out = r.read()
        conn.close()
        return r, out

    def get_json(self, path, token=None):
        r, out = self.http("GET", path, token=token)
        return r, (json.loads(out) if out else None)

    def post_json(self, path, value, token=None):
        r, out = self.http("POST", path, json.dumps(value).encode("utf-8"), {"Content-Type": "application/json"}, token)
        return r, (json.loads(out) if out else None)

    def post_form(self, path, fields):
        r, out = self.http("POST", path, urlencode(fields).encode("utf-8"),
                           {"Content-Type": "application/x-www-form-urlencoded"})
        return r, out

    def mcp(self, token, method="ping", params=None, headers=None, path="/mcp"):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode("utf-8")
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        h.update(headers or {})
        r, out = self.http("POST", path, body, h, token)
        return r, (json.loads(out) if out else None)

    # -- oauth helpers --------------------------------------------------------
    def register(self, **extra):
        meta = {"client_name": "Claude", "redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}
        meta.update(extra)
        return self.post_json("/mcp/oauth/register", meta)

    def passcode(self):
        r, res = self.post_json("/api/oauth/passcode", {}, token="write-tok")
        self.assertEqual(r.status, 201)
        return res["passcode"]

    @staticmethod
    def pkce():
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        return verifier, challenge

    def auth_params(self, client_id, challenge, **over):
        p = {"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "state": "st-123",
             "code_challenge": challenge, "code_challenge_method": "S256", "resource": MCP_URL, "scope": "mcp"}
        p.update(over)
        return {k: v for k, v in p.items() if v is not None}

    def consent(self, params, passcode):
        return self.post_form("/mcp/oauth/authorize", {**params, "passcode": passcode})

    def code_from(self, r):
        self.assertEqual(r.status, 302)
        loc = urlsplit(r.getheader("Location"))
        self.assertEqual(f"{loc.scheme}://{loc.netloc}{loc.path}", REDIRECT)
        return {k: v[0] for k, v in parse_qs(loc.query).items()}

    def token_req(self, **fields):
        r, out = self.post_form("/mcp/oauth/token", fields)
        return r, json.loads(out)

    def check_static_transports(self):
        """Every way the static tokens were accepted before still works, and still only where it did."""
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        for tok, want in (("write-tok", 200), ("mcp-tok", 200), ("read-tok", 401), ("nope", 401)):
            self.assertEqual(self.mcp(tok)[0].status, want, tok)
            self.assertEqual(self.mcp(None, headers={"X-Hub-Token": tok})[0].status, want, tok)
            self.assertEqual(self.post_json("/mcp?token=" + tok, ping)[0].status, want, tok)
        for tok, want in (("write-tok", 200), ("read-tok", 200), ("mcp-tok", 401), ("nope", 401)):
            self.assertEqual(self.get_json("/api/agents", token=tok)[0].status, want, tok)
            self.assertEqual(self.http("GET", "/api/agents", headers={"X-Hub-Token": tok})[0].status, want, tok)
            self.assertEqual(self.get_json("/api/agents?token=" + tok)[0].status, want, tok)
        # a good header wins over a bad query, as before
        self.assertEqual(self.post_json("/mcp?token=nope", ping, token="mcp-tok")[0].status, 200)
        self.assertEqual(self.get_json("/api/health")[0].status, 200)
        self.assertEqual(self.http("GET", "/", token="read-tok")[0].status, 200)
        self.assertEqual(self.http("GET", "/")[0].status, 401)

    def connect(self):
        """register → consent with a fresh passcode → code → tokens."""
        _, reg = self.register()
        verifier, challenge = self.pkce()
        r, _ = self.consent(self.auth_params(reg["client_id"], challenge), self.passcode())
        back = self.code_from(r)
        r, tok = self.token_req(grant_type="authorization_code", code=back["code"], redirect_uri=REDIRECT,
                                client_id=reg["client_id"], code_verifier=verifier, resource=MCP_URL)
        self.assertEqual(r.status, 200, tok)
        return reg["client_id"], tok


class OAuthOffTest(_Base):
    """Default: no HUB_MCP_OAUTH_URL — the hub behaves exactly as before."""
    oauth_url = None

    def test_off_means_unchanged(self):
        self.assertIsNone(self.hub.oauth)
        for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp",
                     "/.well-known/oauth-authorization-server", "/mcp/oauth/authorize", "/mcp/oauth/token"):
            r, res = self.get_json(path)
            self.assertEqual((r.status, res), (401, {"error": "unauthorized"}), path)
        r, res = self.post_json("/mcp/oauth/register", {"redirect_uris": [REDIRECT]})
        self.assertEqual(r.status, 401)
        r, res = self.mcp(None)
        self.assertEqual((r.status, res), (401, {"error": "unauthorized"}))
        self.assertIsNone(r.getheader("WWW-Authenticate"))
        self.assertEqual(self.mcp("mcp-tok")[0].status, 200)
        self.assertEqual(self.mcp("hubat_" + "x" * 43)[0].status, 401)
        # the owner commands say it is off; nothing is created in the database
        r, res = self.post_json("/api/oauth/passcode", {}, token="write-tok")
        self.assertEqual((r.status, res), (404, {"error": "no route POST /api/oauth/passcode"}))    # as any unknown route
        self.assertEqual(self.get_json("/api/oauth/grants", token="read-tok")[0].status, 404)
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(io.StringIO()):
            cli.main(["--hub", f"http://127.0.0.1:{self.port}", "--token", "write-tok", "oauth-code"])
        self.assertIn("オフ", str(cm.exception))
        self.check_static_transports()
        tables = [x["name"] for x in self.store._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        self.assertFalse([t for t in tables if t.startswith("oauth")])


class OAuthNeedsHubTokenTest(_Base):
    token = None

    def test_open_hub_never_enables_oauth(self):
        self.assertIsNone(self.hub.oauth)
        self.assertIn("オフのまま", self.boot_out.getvalue())


class OAuthBadUrlTest(_Base):
    oauth_url = "http://example.com/mcp"

    def test_bad_url_stays_off(self):
        self.assertIsNone(self.hub.oauth)
        self.assertIn("オフのまま", self.boot_out.getvalue())

    def test_url_rules(self):
        self.assertEqual(oauth.normalize_mcp_url("https://hub.example/mcp/"), "https://hub.example/mcp")
        self.assertEqual(oauth.normalize_mcp_url("http://127.0.0.1:9/mcp"), "http://127.0.0.1:9/mcp")
        for bad in ("", "https://hub.example", "https://hub.example/other", "https://u:p@hub.example/mcp",
                    "https://hub.example/mcp?x=1", "ftp://hub.example/mcp", "http://hub.example/mcp",
                    "https://hub.example:99999/mcp", "https://hub.example:abc/mcp", "https://hub exa.mple/mcp",
                    "https://@hub.example/mcp", "https://hub.example/mcp#x", "https://hub_x!.example/mcp",
                    "https://hub..example/mcp", "https://-hub.example/mcp", "https://hub.example./mcp",
                    "https://\u212a.example/mcp", "https://ハブ.example/mcp"):
            with self.assertRaises(ValueError, msg=bad):
                oauth.normalize_mcp_url(bad)


class OAuthFlowTest(_Base):
    def test_discovery(self):
        r, res = self.mcp(None)
        self.assertEqual((r.status, res), (401, {"error": "unauthorized"}))
        self.assertEqual(r.getheader("WWW-Authenticate"),
                         'Bearer resource_metadata="http://127.0.0.1/.well-known/oauth-protected-resource/mcp"')
        r, _ = self.mcp("nope")
        self.assertIn('error="invalid_token"', r.getheader("WWW-Authenticate"))
        for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
            r, prm = self.get_json(path)
            self.assertEqual(r.status, 200)
            self.assertEqual(prm["resource"], MCP_URL)
            self.assertEqual(prm["authorization_servers"], ["http://127.0.0.1"])
        r, asm = self.get_json("/.well-known/oauth-authorization-server")
        self.assertEqual(r.status, 200)
        self.assertEqual(asm["issuer"], "http://127.0.0.1")
        self.assertEqual(asm["authorization_endpoint"], "http://127.0.0.1/mcp/oauth/authorize")
        self.assertEqual(asm["token_endpoint"], "http://127.0.0.1/mcp/oauth/token")
        self.assertEqual(asm["registration_endpoint"], "http://127.0.0.1/mcp/oauth/register")
        self.assertEqual(asm["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(asm["token_endpoint_auth_methods_supported"], ["none"])
        self.assertNotIn("client_id_metadata_document_supported", asm)
        # wrong verbs
        self.assertEqual(self.http("POST", "/.well-known/oauth-authorization-server")[0].status, 405)
        self.assertEqual(self.http("GET", "/mcp/oauth/token")[0].status, 405)
        self.assertEqual(self.http("DELETE", "/mcp/oauth/authorize")[0].status, 405)
        # nothing else under those prefixes opened up
        self.assertEqual(self.get_json("/.well-known/openid-configuration")[0].status, 401)
        self.assertEqual(self.get_json("/mcp/oauth/other")[0].status, 401)

    def test_full_flow_then_mcp(self):
        # like a real client: start from the 401 and follow only what the hub advertises (on the port it really has)
        global MCP_URL
        real = f"http://127.0.0.1:{self.port}"
        self.hub.oauth.mcp_url, self.hub.oauth.issuer = real + "/mcp", real
        old_url, MCP_URL = MCP_URL, real + "/mcp"
        self.addCleanup(lambda: globals().__setitem__("MCP_URL", old_url))

        def local(url):
            self.assertTrue(url.startswith(real + "/"), url)
            return url[len(real):]

        r, _ = self.mcp(None)
        prm_url = re.fullmatch(r'Bearer resource_metadata="([^"]+)"', r.getheader("WWW-Authenticate")).group(1)
        prm = self.get_json(local(prm_url))[1]
        self.assertEqual(prm["resource"], MCP_URL)
        asm = self.get_json(local(prm["authorization_servers"][0] + "/.well-known/oauth-authorization-server"))[1]
        self.assertEqual(asm["issuer"], prm["authorization_servers"][0])
        r, reg = self.post_json(local(asm["registration_endpoint"]), {"client_name": "Claude", "redirect_uris": [REDIRECT]})
        self.assertEqual(r.status, 201)
        self.assertEqual(reg["token_endpoint_auth_method"], "none")
        self.assertNotIn("client_secret", reg)
        verifier, challenge = self.pkce()
        params = self.auth_params(reg["client_id"], challenge)
        r, page = self.http("GET", local(asm["authorization_endpoint"]) + "?" + urlencode(params))
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("X-Frame-Options"), "DENY")
        self.assertEqual(r.getheader("Cache-Control"), "no-store")
        text = page.decode("utf-8")
        self.assertIn('<input type="password" name="passcode"', text)
        self.assertIn("hubctl oauth-code", text)
        self.assertIn("claude.ai", text)
        code_word = self.passcode()
        self.assertRegex(code_word, r"^[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$")
        # submit what the page really rendered: its form, its hidden fields, its action
        form = re.search(r'<form method="post" action="([^"]+)"', text)
        self.assertEqual(form.group(1), "/mcp/oauth/authorize")
        import html as html_mod
        fields = {k: html_mod.unescape(v) for k, v in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', text)}
        self.assertEqual(fields, params)
        fields["passcode"] = " " + code_word.lower().replace("-", " ") + " "       # typed loosely
        r, _ = self.post_form(form.group(1), fields)
        back = self.code_from(r)
        self.assertEqual(back["state"], "st-123")
        r, out = self.post_form(local(asm["token_endpoint"]), dict(
            grant_type="authorization_code", code=back["code"], redirect_uri=REDIRECT,
            client_id=reg["client_id"], code_verifier=verifier, resource=MCP_URL))
        tok = json.loads(out)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("Cache-Control"), "no-store")
        self.assertEqual((tok["token_type"], tok["expires_in"], tok["scope"]), ("Bearer", 3600, "mcp"))
        at = tok["access_token"]

        r, res = self.mcp(at, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        self.assertEqual(r.status, 200)
        self.assertEqual(res["result"]["serverInfo"]["name"], "agent-hub")
        r, res = self.mcp(at, "tools/list")
        self.assertEqual(len(res["result"]["tools"]), 12)
        self.assertEqual(res, self.mcp("mcp-tok", "tools/list")[1])     # exactly what HUB_MCP_TOKEN sees, no more
        r, res = self.mcp(at, "tools/call", {"name": "list_agents", "arguments": {"include_offline": True}})
        self.assertIn("fake-x", res["result"]["content"][0]["text"])

        # an OAuth token opens POST /mcp and nothing else, and only in the Authorization header
        self.assertEqual(self.get_json("/api/agents", token=at)[0].status, 401)
        self.assertEqual(self.post_json("/api/runs", {"recipe": "single", "title": "t", "spec": {}}, token=at)[0].status, 401)
        self.assertEqual(self.post_json("/api/oauth/passcode", {}, token=at)[0].status, 401)
        self.assertEqual(self.get_json("/api/oauth/grants", token=at)[0].status, 401)
        self.assertEqual(self.mcp(None, path="/mcp?token=" + at)[0].status, 401)
        self.assertEqual(self.mcp(None, headers={"X-Hub-Token": at})[0].status, 401)
        self.assertEqual(self.get_json("/?token=" + at)[0].status, 401)

        # only SHA-256 hashes are stored
        row = dict(self.store._conn.execute("SELECT * FROM oauth_grants").fetchone())
        sha = lambda s: hashlib.sha256(s.encode()).hexdigest()  # noqa: E731
        self.assertEqual((row["access_hash"], row["refresh_hash"], row["code_hash"]),
                         (sha(at), sha(tok["refresh_token"]), sha(back["code"])))
        self.assertEqual(row["resource"], MCP_URL)
        dump = json.dumps(row)
        for secret in (at, tok["refresh_token"], back["code"], verifier, challenge):
            self.assertNotIn(secret, dump)
        listed = json.dumps(self.get_json("/api/oauth/grants", token="write-tok")[1])
        for secret in (at, tok["refresh_token"], back["code"], sha(at), sha(tok["refresh_token"])):
            self.assertNotIn(secret, listed)
        # nothing secret went to the log
        joined = "\n".join(self.logs)
        for secret in (code_word, code_word.replace("-", ""), back["code"], at, tok["refresh_token"], verifier, challenge, "st-123"):
            self.assertNotIn(secret, joined)
        self.assertTrue(any("つながった" in line for line in self.logs))

    def test_bearer_tokens_unchanged_while_on(self):
        self.check_static_transports()
        self.assertEqual(self.mcp(None)[0].status, 401)
        r, _ = self.http("GET", "/mcp", token="mcp-tok")
        self.assertEqual((r.status, r.getheader("Allow")), (405, "POST"))

    def test_pkce_is_mandatory(self):
        _, reg = self.register()
        verifier, challenge = self.pkce()
        word = self.passcode()
        for over in ({"code_challenge": None, "code_challenge_method": None}, {"code_challenge_method": "plain"},
                     {"code_challenge_method": None}, {"code_challenge": "short"}):
            params = self.auth_params(reg["client_id"], challenge, **over)
            for r in (self.http("GET", "/mcp/oauth/authorize?" + urlencode(params))[0],
                      self.consent(params, word)[0]):
                back = self.code_from(r)
                self.assertEqual(back["error"], "invalid_request", over)
                self.assertNotIn("code", back)
        # a refused request never consumed the passcode: that same one still works. Now the token side.
        params = self.auth_params(reg["client_id"], challenge)
        back = self.code_from(self.consent(params, word)[0])
        r, res = self.token_req(grant_type="authorization_code", code=back["code"], redirect_uri=REDIRECT,
                                client_id=reg["client_id"])
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))
        back = self.code_from(self.consent(params, self.passcode())[0])
        r, res = self.token_req(grant_type="authorization_code", code=back["code"], redirect_uri=REDIRECT,
                                client_id=reg["client_id"], code_verifier=self.pkce()[0])
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))
        # ...and that failed try burned the code: the right verifier is too late
        r, res = self.token_req(grant_type="authorization_code", code=back["code"], redirect_uri=REDIRECT,
                                client_id=reg["client_id"], code_verifier=verifier)
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))

    def test_redirect_must_be_claudes(self):
        for uris in (["https://evil.example/cb"], [REDIRECT, "https://evil.example/cb"], [REDIRECT + "/x"],
                     ["https://claude.ai.evil.example/api/mcp/auth_callback"], ["http://claude.ai/api/mcp/auth_callback"],
                     ["http://localhost:3118/callback"], [], "x"):
            r, res = self.register(redirect_uris=uris)
            self.assertEqual((r.status, res["error"]), (400, "invalid_redirect_uri"), uris)
        self.assertTrue(any("evil.example" in line for line in self.logs))   # refused address is recorded (no query)
        _, reg = self.register()
        _, challenge = self.pkce()
        word = self.passcode()
        for bad in ("https://evil.example/cb", REDIRECT + "?x=1", REDIRECT + "/", None):
            params = self.auth_params(reg["client_id"], challenge, redirect_uri=bad)
            for r, out in (self.http("GET", "/mcp/oauth/authorize?" + urlencode(params)), self.consent(params, word)):
                self.assertEqual(r.status, 400, bad)
                self.assertIsNone(r.getheader("Location"))
        params = self.auth_params("hubc_unknown", challenge)
        r, _ = self.consent(params, word)
        self.assertEqual(r.status, 400)
        self.assertIsNone(r.getheader("Location"))
        # none of that used up the passcode; a redirect different from the one the code was issued for is refused
        verifier, challenge = self.pkce()
        back = self.code_from(self.consent(self.auth_params(reg["client_id"], challenge), word)[0])
        r, res = self.token_req(grant_type="authorization_code", code=back["code"], redirect_uri="https://evil.example/cb",
                                client_id=reg["client_id"], code_verifier=verifier)
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))

    def test_code_is_single_use_and_replay_cuts_the_grant(self):
        _, reg = self.register()
        verifier, challenge = self.pkce()
        back = self.code_from(self.consent(self.auth_params(reg["client_id"], challenge), self.passcode())[0])
        args = dict(grant_type="authorization_code", code=back["code"], redirect_uri=REDIRECT,
                    client_id=reg["client_id"], code_verifier=verifier)
        r, tok = self.token_req(**args)
        self.assertEqual(r.status, 200)
        self.assertEqual(self.mcp(tok["access_token"])[0].status, 200)
        r, res = self.token_req(**args)
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))
        self.assertEqual(self.mcp(tok["access_token"])[0].status, 401)      # the first use's tokens die too
        r, res = self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=reg["client_id"])
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))

    def test_code_expires_and_is_bound_to_the_client(self):
        _, reg = self.register()
        _, other = self.register(client_name="other")
        verifier, challenge = self.pkce()
        params = self.auth_params(reg["client_id"], challenge)
        back = self.code_from(self.consent(params, self.passcode())[0])
        self.now += oauth.CODE_TTL + 1
        r, res = self.token_req(grant_type="authorization_code", code=back["code"], redirect_uri=REDIRECT,
                                client_id=reg["client_id"], code_verifier=verifier)
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))
        back = self.code_from(self.consent(params, self.passcode())[0])
        r, res = self.token_req(grant_type="authorization_code", code=back["code"], redirect_uri=REDIRECT,
                                client_id=other["client_id"], code_verifier=verifier)
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))
        r, res = self.token_req(grant_type="authorization_code", code="nope", redirect_uri=REDIRECT,
                                client_id=reg["client_id"], code_verifier=verifier)
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))

    def test_passcode_rules(self):
        _, reg = self.register()
        _, challenge = self.pkce()
        params = self.auth_params(reg["client_id"], challenge)
        # none issued yet
        r, out = self.consent(params, "ABCD-EFGH")
        self.assertEqual(r.status, 403)
        self.assertIsNone(r.getheader("Location"))
        self.assertIn("合言葉が違うか、切れています", out.decode("utf-8"))
        # expired after 5 minutes
        word = self.passcode()
        self.now += oauth.PASSCODE_TTL + 1
        self.assertEqual(self.consent(params, word)[0].status, 403)
        # single use
        word = self.passcode()
        self.assertEqual(self.consent(params, word)[0].status, 302)
        self.assertEqual(self.consent(params, word)[0].status, 403)
        # a new one replaces the old one
        old, new = self.passcode(), self.passcode()
        self.assertEqual(self.consent(params, old)[0].status, 403)
        self.assertEqual(self.consent(params, new)[0].status, 302)
        # four wrong tries are forgiven, the fifth throws the passcode away ("1" is never in a passcode)
        word = self.passcode()
        for _ in range(oauth.PASSCODE_MAX_FAILS - 1):
            self.assertEqual(self.consent(params, "1111-1111")[0].status, 403)
        self.assertEqual(self.consent(params, word)[0].status, 302)
        word = self.passcode()
        for _ in range(oauth.PASSCODE_MAX_FAILS):
            self.assertEqual(self.consent(params, "1111-1111")[0].status, 403)
        self.assertEqual(self.consent(params, word)[0].status, 403)
        self.assertEqual(self.consent(params, "")[0].status, 403)
        # a log that cannot be written never keeps a passcode alive
        word = self.passcode()
        self.hub.oauth._sink = lambda line: (_ for _ in ()).throw(BrokenPipeError())
        for _ in range(oauth.PASSCODE_MAX_FAILS):
            self.assertEqual(self.consent(params, "1111-1111")[0].status, 403)
        self.assertEqual(self.consent(params, word)[0].status, 403)

    def test_passcode_needs_the_write_token(self):
        _, tok = self.connect()
        for t in (None, "read-tok", "mcp-tok", tok["access_token"]):
            self.assertEqual(self.post_json("/api/oauth/passcode", {}, token=t)[0].status, 401, t)
            self.assertEqual(self.post_json("/api/oauth/grants/all/revoke", {}, token=t)[0].status, 401, t)

    def test_access_expiry_refresh_and_rotation(self):
        client_id, tok = self.connect()
        at, rt = tok["access_token"], tok["refresh_token"]
        self.now += oauth.ACCESS_TTL + 1
        r, _ = self.mcp(at)
        self.assertEqual(r.status, 401)
        self.assertIn("invalid_token", r.getheader("WWW-Authenticate"))
        r, res = self.token_req(grant_type="refresh_token", refresh_token=rt, client_id="hubc_other")
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))
        r, tok2 = self.token_req(grant_type="refresh_token", refresh_token=rt, client_id=client_id, resource=MCP_URL)
        self.assertEqual(r.status, 200)
        self.assertNotEqual(tok2["refresh_token"], rt)
        self.assertEqual(self.mcp(tok2["access_token"])[0].status, 200)
        self.assertEqual(self.mcp(at)[0].status, 401)
        # refreshing early also retires the previous access token
        r, tok3 = self.token_req(grant_type="refresh_token", refresh_token=tok2["refresh_token"], client_id=client_id)
        self.assertEqual(self.mcp(tok2["access_token"])[0].status, 401)
        self.assertEqual(self.mcp(tok3["access_token"])[0].status, 200)
        # the refresh token dies after 30 idle days
        self.now += oauth.REFRESH_TTL + 1
        r, res = self.token_req(grant_type="refresh_token", refresh_token=tok3["refresh_token"], client_id=client_id)
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))

    def test_rotated_refresh_token_reuse_cuts_the_grant(self):
        client_id, tok = self.connect()
        r, tok2 = self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=client_id)
        self.assertEqual(r.status, 200)
        # right after the rotation: refused, but the connection lives (the same client racing itself)
        r, res = self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=client_id)
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))
        self.assertEqual(self.mcp(tok2["access_token"])[0].status, 200)
        # later: someone holds a copy → the whole connection is cut
        self.now += oauth.REFRESH_REUSE_GRACE + 1
        r, res = self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=client_id)
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))
        self.assertEqual(self.mcp(tok2["access_token"])[0].status, 401)
        r, res = self.token_req(grant_type="refresh_token", refresh_token=tok2["refresh_token"], client_id=client_id)
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))

    def test_list_and_revoke(self):
        client_id, tok = self.connect()
        self.now += 10
        client_b, tok_b = self.connect()
        r, res = self.get_json("/api/oauth/grants", token="write-tok")
        self.assertEqual(r.status, 200)
        self.assertEqual([g["status"] for g in res["grants"]], ["active", "active"])
        self.assertNotIn(tok["access_token"], json.dumps(res))
        gid = res["grants"][-1]["id"]                              # newest first: the last one is the first connection
        self.assertEqual(self.mcp(tok["access_token"])[0].status, 200)
        r, res = self.post_json(f"/api/oauth/grants/{gid}/revoke", {}, token="write-tok")
        self.assertEqual(res, {"revoked": 1})
        self.assertEqual(self.mcp(tok["access_token"])[0].status, 401)
        self.assertEqual(self.mcp(tok_b["access_token"])[0].status, 200)
        r, res = self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=client_id)
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))
        r, tok_b = self.token_req(grant_type="refresh_token", refresh_token=tok_b["refresh_token"], client_id=client_b)
        self.assertEqual(r.status, 200)                             # the other connection is untouched
        self.assertEqual(self.post_json(f"/api/oauth/grants/{gid}/revoke", {}, token="write-tok")[1], {"revoked": 0})
        self.assertEqual(self.post_json("/api/oauth/grants/all/revoke", {}, token="write-tok")[1], {"revoked": 1})
        self.assertEqual(self.mcp(tok["access_token"])[0].status, 401)
        self.assertEqual(self.mcp(tok_b["access_token"])[0].status, 401)
        self.assertEqual(self.mcp("mcp-tok")[0].status, 200)       # the static token is untouched by revokes

    def test_hubctl_commands(self):
        def run(*argv):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                cli.main(["--hub", f"http://127.0.0.1:{self.port}", "--token", "write-tok", *argv])
            return out.getvalue(), err.getvalue()

        out, _ = run("oauth-code")
        word = re.search(r"合言葉: (\S+)", out).group(1)
        _, reg = self.register()
        verifier, challenge = self.pkce()
        back = self.code_from(self.consent(self.auth_params(reg["client_id"], challenge), word)[0])
        r, tok = self.token_req(grant_type="authorization_code", code=back["code"], redirect_uri=REDIRECT,
                                client_id=reg["client_id"], code_verifier=verifier)
        out, _ = run("oauth-list")
        self.assertIn("active", out)
        self.assertIn("Claude", out)
        self.assertNotIn(tok["access_token"], out)
        gid = out.split()[0]
        self.assertIn("1 件", run("oauth-revoke", gid)[0])
        self.assertEqual(self.mcp(tok["access_token"])[0].status, 401)
        self.assertIn("revoked", run("oauth-list")[0])
        self.assertIn("無かった", run("oauth-revoke", gid)[0])

    def test_registration_limits_and_hostile_input(self):
        r, reg = self.register(client_name='<script>alert(1)</script>"\n\x1b[31m' + "x" * 300,
                               token_endpoint_auth_method="client_secret_post")
        self.assertEqual(r.status, 201)
        self.assertEqual(reg["token_endpoint_auth_method"], "none")     # always a public client
        self.assertLessEqual(len(reg["client_name"]), 80)
        _, challenge = self.pkce()
        params = self.auth_params(reg["client_id"], challenge, state='"><script>x</script>')
        r, page = self.http("GET", "/mcp/oauth/authorize?" + urlencode(params))
        text = page.decode("utf-8")
        self.assertNotIn("<script>", text)
        self.assertIn("&lt;script&gt;", text)
        self.assertFalse(any("\x1b" in line or "\n" in line for line in self.logs))
        # repeated parameters, wrong resource, unknown grant type, junk bodies
        r, _ = self.http("GET", "/mcp/oauth/authorize?" + urlencode(params) + "&client_id=" + reg["client_id"])
        self.assertEqual(r.status, 400)
        r, _ = self.http("GET", "/mcp/oauth/authorize?redirect_uri=&" + urlencode(params))       # blank + real = repeated
        self.assertEqual(r.status, 400)
        self.assertIsNone(r.getheader("Location"))
        back = self.code_from(self.http("GET", "/mcp/oauth/authorize?" + urlencode({**params, "resource": "https://other.example/mcp"}))[0])
        self.assertEqual(back["error"], "invalid_target")
        back = self.code_from(self.http("GET", "/mcp/oauth/authorize?" + urlencode({**params, "response_type": "token"}))[0])
        self.assertEqual(back["error"], "unsupported_response_type")
        self.assertEqual(self.token_req(grant_type="client_credentials")[1]["error"], "unsupported_grant_type")
        self.assertEqual(self.token_req(grant_type="password", username="a", password="b")[1]["error"], "unsupported_grant_type")
        self.assertEqual(self.token_req(grant_type="refresh_token", refresh_token="x", resource="https://o.example/mcp")[1]["error"], "invalid_grant")
        self.assertEqual(self.http("POST", "/mcp/oauth/register", b"[1]")[0].status, 400)
        self.assertEqual(self.http("POST", "/mcp/oauth/register", b'{"redirect_uris": ' + b"9" * 6000 + b"}")[0].status, 400)
        self.assertEqual(self.http("POST", "/mcp/oauth/register", b"[" * 8000)[0].status, 400)
        self.assertEqual(self.http("POST", "/mcp/oauth/register", b"\xff\xfe")[0].status, 400)
        self.assertEqual(self.http("POST", "/mcp/oauth/token", b"\xff\xfe")[0].status, 400)
        r, out = self.http("POST", "/mcp/oauth/register", b"x" * (oauth.MAX_BODY + 1))
        self.assertEqual(r.status, 413)
        # at most 10 registrations an hour (1 used above)
        for _ in range(oauth.REGISTER_PER_HOUR - 1):
            self.assertEqual(self.register()[0].status, 201)
        self.assertEqual(self.register()[0].status, 429)
        self.now += 3601
        self.assertEqual(self.register()[0].status, 201)

    def test_token_request_may_omit_what_oauth21_dropped(self):
        _, reg = self.register()
        verifier, challenge = self.pkce()
        back = self.code_from(self.consent(self.auth_params(reg["client_id"], challenge), self.passcode())[0])
        r, tok = self.token_req(grant_type="authorization_code", code=back["code"], client_id=reg["client_id"],
                                code_verifier=verifier)             # no redirect_uri
        self.assertEqual(r.status, 200)
        r, tok2 = self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"])    # no client_id
        self.assertEqual(r.status, 200)
        self.assertEqual(self.mcp(tok2["access_token"])[0].status, 200)
        # the code exchange still needs the client it was issued to
        back = self.code_from(self.consent(self.auth_params(reg["client_id"], challenge), self.passcode())[0])
        r, res = self.token_req(grant_type="authorization_code", code=back["code"], code_verifier=verifier)
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))

    def test_first_grant_of_an_old_registration_keeps_its_client(self):
        _, reg = self.register()
        self.now += 2 * 86400                                       # registered two days ago, never connected
        verifier, challenge = self.pkce()
        params = self.auth_params(reg["client_id"], challenge)
        back = self.code_from(self.consent(params, self.passcode())[0])
        r, tok = self.token_req(grant_type="authorization_code", code=back["code"], client_id=reg["client_id"],
                                code_verifier=verifier)
        self.assertEqual(r.status, 200)
        self.assertIsNotNone(self.hub.oauth._client(reg["client_id"]))
        self.assertEqual(self.http("GET", "/mcp/oauth/authorize?" + urlencode(params))[0].status, 200)

    def test_access_log_keeps_no_query_and_bad_framing_is_answered(self):
        import os
        from unittest import mock
        client_id, tok = self.connect()
        _, challenge = self.pkce()
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"HUB_LOG": "1"}), contextlib.redirect_stderr(err):
            self.assertEqual(self.mcp(None, path="/mcp?token=" + tok["access_token"])[0].status, 401)
            self.assertEqual(self.mcp(None, path="/mcp?token=mcp-tok")[0].status, 200)
            self.http("GET", "/mcp/oauth/authorize?" + urlencode(self.auth_params(client_id, challenge, state="st-secret")))
            self.assertEqual(self.get_json("/.well-known/oauth-authorization-server?x=y-secret")[0].status, 200)
            self.assertEqual(self.get_json("/api/agents?limit=7", token="read-tok")[0].status, 200)
        logged = err.getvalue()
        self.assertIn("POST /mcp?… ", logged)
        self.assertIn("GET /mcp/oauth/authorize?… ", logged)
        self.assertIn("GET /api/agents?… ", logged)                 # while OAuth is on, no query at all is logged
        for secret in (tok["access_token"], "mcp-tok", "st-secret", "y-secret", challenge, client_id, "limit=7"):
            self.assertNotIn(secret, logged)
        # framing the hub does not understand gets a plain 400 and nothing is acted on
        form = urlencode({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]}).encode()
        for headers in ({"Content-Length": "abc"}, {"Content-Length": "-5"}, {"Transfer-Encoding": "chunked"},
                        {"Content-Length": "1_0"}, {"Content-Length": "+%d" % len(form)}, {"Transfer-Encoding": ""}):
            r, out = self.http("POST", "/mcp/oauth/token", form, headers=headers)
            self.assertEqual(r.status, 400, headers)
        import socket
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)       # a body cut short
        s.sendall(b"POST /mcp/oauth/token HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % (len(form) + 10) + form)
        s.shutdown(socket.SHUT_WR)
        self.assertIn(b" 400 ", s.recv(4096).split(b"\r\n")[0])
        s.close()
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)       # too big: refused before the body is sent
        s.sendall(b"POST /mcp/oauth/register HTTP/1.1\r\nHost: x\r\nContent-Length: 999999\r\n\r\n")
        self.assertIn(b" 413 ", s.recv(4096).split(b"\r\n")[0])
        s.close()
        self.assertEqual(self.mcp(tok["access_token"])[0].status, 200)         # none of those rotated anything
        self.assertEqual(self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"])[0].status, 200)
        self.assertEqual(self.token_req()[1]["error"], "invalid_request")

    def test_replay_long_after_and_after_restart_still_cuts(self):
        _, reg = self.register()
        verifier, challenge = self.pkce()
        params = self.auth_params(reg["client_id"], challenge)
        back = self.code_from(self.consent(params, self.passcode())[0])
        args = dict(grant_type="authorization_code", code=back["code"], client_id=reg["client_id"], code_verifier=verifier)
        r, tok = self.token_req(**args)
        self.assertEqual(r.status, 200)
        self.now += 3600 * 5
        self.code_from(self.consent(params, self.passcode())[0])        # another authorization cleans old codes up
        r, tok = self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"])
        # the hub restarts: nothing in memory survives
        self.hub.oauth = oauth.OAuth(self.store, MCP_URL, clock=lambda: self.now, log=self.logs.append)
        self.assertEqual(self.mcp(tok["access_token"])[0].status, 200)
        r, res = self.token_req(**args)                                 # the old code comes back
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))
        self.assertEqual(self.mcp(tok["access_token"])[0].status, 401)
        r, res = self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"])
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))

    def test_tokens_die_when_the_configured_resource_changes(self):
        client_id, tok = self.connect()
        self.hub.oauth = oauth.OAuth(self.store, "https://other.example/mcp", clock=lambda: self.now, log=self.logs.append)
        self.assertEqual(self.mcp(tok["access_token"])[0].status, 401)
        r, res = self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"])
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))
        self.assertEqual(self.mcp("mcp-tok")[0].status, 200)
        self.assertEqual([g["status"] for g in self.get_json("/api/oauth/grants", token="write-tok")[1]["grants"]], ["other-url"])

    def test_replay_is_noticed_before_the_resource_check(self):
        _, reg = self.register()
        verifier, challenge = self.pkce()
        back = self.code_from(self.consent(self.auth_params(reg["client_id"], challenge), self.passcode())[0])
        args = dict(grant_type="authorization_code", code=back["code"], client_id=reg["client_id"], code_verifier=verifier)
        r, tok = self.token_req(**args)
        r, res = self.token_req(**args, resource="https://other.example/mcp")     # replay dressed with another resource
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))
        self.assertEqual(self.mcp(tok["access_token"])[0].status, 401)
        client_id, tok = self.connect()
        r, tok2 = self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"])
        self.now += oauth.REFRESH_REUSE_GRACE + 1
        r, res = self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"], resource="https://other.example/mcp")
        self.assertEqual((r.status, res["error"]), (400, "invalid_grant"))
        self.assertEqual(self.mcp(tok2["access_token"])[0].status, 401)
        # a live token asked for another resource: refused, and nothing rotates
        client_id, tok = self.connect()
        r, res = self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"], resource="https://other.example/mcp")
        self.assertEqual((r.status, res["error"]), (400, "invalid_target"))
        self.assertEqual(self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"])[0].status, 200)

    def test_outstanding_code_keeps_its_client_through_cleanup(self):
        _, reg = self.register()
        self.now += 2 * 86400
        verifier, challenge = self.pkce()
        back = self.code_from(self.consent(self.auth_params(reg["client_id"], challenge), self.passcode())[0])
        self.assertEqual(self.register(client_name="someone else")[0].status, 201)      # runs the cleanup
        r, tok = self.token_req(grant_type="authorization_code", code=back["code"], client_id=reg["client_id"],
                                code_verifier=verifier)
        self.assertEqual(r.status, 200)

    def test_races_have_one_winner(self):
        def together(n, fn):
            gate, out = threading.Barrier(n), [None] * n

            def run(i):
                gate.wait()
                out[i] = fn()
            threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            return out

        _, reg = self.register()
        verifier, challenge = self.pkce()
        params = self.auth_params(reg["client_id"], challenge)
        # one passcode, eight simultaneous consents: one code
        word = self.passcode()
        got = together(8, lambda: self.consent(params, word)[0])
        self.assertEqual(sorted(r.status for r in got), [302] + [403] * 7)
        back = self.code_from(next(r for r in got if r.status == 302))
        # one code, eight simultaneous exchanges: one grant — and the losers are replays, so even that one is cut
        args = dict(grant_type="authorization_code", code=back["code"], client_id=reg["client_id"], code_verifier=verifier)
        got = together(8, lambda: self.token_req(**args))
        self.assertEqual(sorted(r.status for r, _ in got), [200] + [400] * 7)
        self.assertEqual(self.store._conn.execute("SELECT COUNT(*) AS n FROM oauth_grants").fetchone()["n"], 1)
        # one refresh token, eight simultaneous refreshes: one rotation
        _, tok = self.connect()
        got = together(8, lambda: self.token_req(grant_type="refresh_token", refresh_token=tok["refresh_token"]))
        self.assertEqual(sorted(r.status for r, _ in got), [200] + [400] * 7)
        winner = next(t for r, t in got if r.status == 200)
        self.assertEqual(self.mcp(winner["access_token"])[0].status, 200)   # racing itself does not cut the connection
        live = self.store._conn.execute("SELECT COUNT(*) AS n FROM oauth_grants WHERE revoked_at IS NULL").fetchone()["n"]
        self.assertEqual(live, 1)       # (the code shown eight times at once above did cut its own grant)

    def test_client_table_is_capped_and_keeps_connected_clients(self):
        client_id, tok = self.connect()
        oa = self.hub.oauth
        for i in range(oauth.MAX_CLIENTS + 5):
            oa._register_times.clear()
            self.assertEqual(self.register(client_name=f"c{i}")[0].status, 201)
        n = self.store._conn.execute("SELECT COUNT(*) AS n FROM oauth_clients").fetchone()["n"]
        self.assertEqual(n, oauth.MAX_CLIENTS)
        self.assertIsNotNone(oa._client(client_id))                  # the one with a live grant survived
        self.assertEqual(self.mcp(tok["access_token"])[0].status, 200)
        # unfinished registrations are dropped after a day
        self.now += 86400 + 1
        oa._register_times.clear()
        self.register()
        n = self.store._conn.execute("SELECT COUNT(*) AS n FROM oauth_clients").fetchone()["n"]
        self.assertEqual(n, 2)


if __name__ == "__main__":
    unittest.main()
