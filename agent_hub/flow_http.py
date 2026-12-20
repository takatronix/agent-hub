"""HTTP side of the flow ledger: the hub's request handler plus caller context, refusal / MCP / read
records, the /flow and /settings pages and the /api/audit routes.

Kept as a subclass so server.py stays the plain hub. Nothing here can change or delete a ledger row:
the only writes are the settings (human UI only, each change recorded) and "verify now".
"""
from __future__ import annotations

import hmac
import time
from typing import Any

from . import audit, flow, mcp_server, ui_flow
from .client import HubClient
from .server import ApiError, Handler


class _CountingWriter:
    """Wraps a response stream: every write is added to the caller's read counter."""

    def __init__(self, raw: Any, ledger: audit.Ledger, ctx: audit.Ctx):
        self._raw, self._ledger, self._ctx = raw, ledger, ctx

    def write(self, data: bytes) -> Any:
        n = self._raw.write(data)       # raises when the reader is gone: then nothing is counted
        if not data.startswith(b"HTTP/"):   # the response head is not payload (plain GETs count the body only)
            self._ledger.note_read(self._ctx, len(data), requests=0)
        return n

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


class FlowHandler(Handler):
    _ctx: audit.Ctx | None = None
    _status = 0
    _sent = 0

    # -- per-request bookkeeping --------------------------------------------------------------------
    def _dispatch(self, method: str) -> None:
        self._ctx, self._status, self._sent = None, 0, 0
        try:
            super()._dispatch(method)
        finally:
            ctx, led = self._ctx, self.hub.ledger
            audit.set_current(None)
            if ctx is not None:
                if self._status == 401 or (method != "GET" and 400 <= self._status < 500):
                    led.refused(ctx, self._status)
                elif method == "GET" and self._status == 200 and ctx.path.startswith("/api/") \
                        and ctx.path not in ("/api/health", "/api/stream"):
                    led.note_read(ctx, self._sent)
                elif method != "GET" and 200 <= self._status < 300 and ctx.rows == 0 and not ctx.internal \
                        and ctx.path.startswith("/api/") and ctx.path not in audit.QUIET_WRITES:
                    try:
                        size = int(self.headers.get("Content-Length") or 0)
                    except (TypeError, ValueError):
                        size = 0
                    led.unrecorded_write(ctx, self._status, size)

    def _authorized(self, method: str, path: str, query: dict) -> bool:
        ok = super()._authorized(method, path, query)
        self._ctx = audit.request_ctx(self.hub, self, method, path, query, ok)
        audit.set_current(self._ctx)
        return ok

    def send_response(self, code: int, message: str | None = None) -> None:
        self._status = int(code)
        super().send_response(code, message)

    def send_header(self, keyword: str, value: str) -> None:
        if keyword.lower() == "content-length":
            try:
                self._sent = int(value)
            except ValueError:
                pass
        super().send_header(keyword, value)

    # -- MCP over HTTP: one row per JSON-RPC request; the hub's own follow-up calls carry the caller ----
    def _mcp_headers(self) -> dict[str, str]:
        ctx = self._ctx
        name = self.hub.ledger.identify(ctx)[0] if ctx is not None else "mcp"
        return {"X-Hub-Internal": self.hub.internal_secret, "X-Hub-Actor": name, "X-Hub-Cred": ctx.cred if ctx is not None else ""}

    def _mcp_one(self, msg: dict[str, Any], client: HubClient) -> dict[str, Any] | None:
        t0 = time.time()
        res = None
        try:
            res = mcp_server.handle(msg, max_wait=self.hub.mcp_max_wait, client=client)
            return res
        finally:
            if self._ctx is not None:
                self.hub.ledger.mcp_call(self._ctx, msg, res, int((time.time() - t0) * 1000))

    # -- pages ---------------------------------------------------------------------------------------
    def _html(self, path: str, query: dict) -> None:
        if path == "/" or path.startswith(("/runs/", "/projects/")) or path in ("/flow", "/settings"):
            return self._raw(ui_flow.page().encode("utf-8"), "text/html; charset=utf-8")
        raise ApiError(404, "not found")

    # -- /api/audit ----------------------------------------------------------------------------------
    def _api(self, method: str, path: str, query: dict) -> None:
        if path.startswith("/api/audit/"):
            return self._audit_api(method, path, query)
        if path == "/api/stream" and method == "GET" and self._ctx is not None:
            # the live stream carries every transcript line and never "finishes": count it as it flows
            self.hub.ledger.note_read(self._ctx, 0)
            self.wfile = _CountingWriter(self.wfile, self.hub.ledger, self._ctx)
        return super()._api(method, path, query)

    def _audit_api(self, method: str, path: str, query: dict) -> None:
        hub, led = self.hub, self.hub.ledger
        q1 = lambda k, d=None: (query.get(k) or [d])[0]  # noqa: E731
        if path == "/api/audit/summary" and method == "GET":
            return self._json(flow.summary(led, q1("period", "24h")))
        if path == "/api/audit/entries" and method == "GET":
            try:
                limit, offset = int(q1("limit", 100)), int(q1("offset", 0))
            except ValueError:
                raise ApiError(400, "limit and offset must be integers")
            return self._json(flow.entries(led, q1("period", "24h"), src=q1("src", ""), dst=q1("dst", ""), kind=q1("kind", ""),
                                           failed=q1("failed") in ("1", "true"), flagged=q1("flagged") in ("1", "true"),
                                           limit=limit, offset=offset))
        if path == "/api/audit/head" and method == "GET":
            return self._json(led.head())
        if path == "/api/audit/verify" and method == "GET":
            return self._json({"verify": led.last_verify(), "head": led.head()})
        if path == "/api/audit/verify" and method == "POST":
            w = self._body().get("witness")
            if w is not None and not (isinstance(w, list) and len(w) <= 10000):
                raise ApiError(400, "witness must be a list of {seq, hash}")
            return self._json({"verify": led.verify(w), "head": led.head()})
        if path == "/api/audit/settings" and method == "GET":
            return self._json({"settings": led.settings(), "defaults": audit.DEFAULTS,
                               "min_retention_days": audit.MIN_RETENTION_DAYS, "admin_required": bool(hub.admin_token),
                               "permissions": flow.permissions(hub)})
        if path == "/api/audit/settings" and method == "POST":
            return self._settings_post()
        raise ApiError(404, f"no route {method} {path}")

    def _settings_post(self) -> None:
        """Thresholds and the recording switch. Human UI only: not reachable through /mcp (no tool, and the
        hub's own MCP calls are turned away here), not for callers that say they are an agent or a runner,
        and - when HUB_ADMIN_TOKEN is set - only with that key. Every attempt, allowed or not, is a row."""
        hub, led, ctx = self.hub, self.hub.ledger, self._ctx
        changes = self._body().get("changes")
        if not isinstance(changes, dict) or not changes:
            raise ApiError(400, "missing changes")
        name, kind, verified = led.identify(ctx)
        why = ""
        if ctx is None or ctx.internal or ctx.via != "http-api" or ctx.parent_task or kind in ("agent", "runner", "mcp-client"):
            why = "settings can only be changed from the web UI"
        elif hub.admin_token and not hmac.compare_digest((self.headers.get("X-Hub-Admin") or "").encode(), hub.admin_token.encode()):
            why = "the admin key (HUB_ADMIN_TOKEN) is needed to change settings"
        if why:
            led.append("settings.change", ctx=ctx, src=name, src_kind=kind, verified=verified, dst="hub", outcome="refused",
                       detail={"keys": sorted(audit.clean(k, 40) for k in changes)[:20]})
            return self._json({"error": why}, 403)
        try:
            new = led.set_settings(changes, ctx)
        except ValueError as e:
            raise ApiError(400, str(e))
        return self._json({"settings": new})
