from __future__ import annotations

import json
import os
import queue
import re
import secrets
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .recipes import Orchestrator
from . import league
from . import mcp_server
from . import oauth as oauth_mod
from .notify import Notifier
from .client import HubClient
from .store import Store
from .util import load_dotenv, now_iso
from . import ui
from . import audit


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class Hub:
    """Shared state for all request handler threads."""

    def __init__(self, store: Store, token: str | None, read_token: str | None, reaper: bool = True,
                 scheduler: bool = True, notifier: Notifier | None = None, mcp_token: str | None = None,
                 mcp_max_wait: float = 45.0, mcp_oauth_url: str | None = None):
        self.store = store
        self.token = token or None
        self.read_token = read_token or None
        self.mcp_token = mcp_token or None      # extra token accepted only by POST /mcp (remote MCP clients such as Grok)
        self.mcp_max_wait = mcp_max_wait        # cap on blocking MCP tool calls over HTTP (seconds)
        self.oauth: oauth_mod.OAuth | None = None  # OAuth for POST /mcp (Claude のカスタムコネクタ). Off unless configured
        if mcp_oauth_url:
            if not self.token:
                print("oauth: HUB_TOKEN が無いので OAuth はオフのまま（合言葉を出す口を守れない）", flush=True)
            else:
                try:
                    self.oauth = oauth_mod.OAuth(store, mcp_oauth_url)
                except ValueError as e:
                    print(f"oauth: HUB_MCP_OAUTH_URL が使えないので OAuth はオフのまま: {e}", flush=True)
        self.orch = Orchestrator(store)
        self.notifier = notifier or Notifier()
        self.subscribers: list[tuple[str | None, queue.Queue]] = []
        self.wakeup = threading.Condition()
        self._notify_status: dict[str, str] = {}  # run_id -> last seen status (for idempotent notify)
        self._last_prune_day: str | None = None
        store.listeners.append(self._on_event)
        # flow ledger (who -> whom, how much): its own file next to the hub DB. See audit.py / docs/audit.md
        self.internal_secret = secrets.token_hex(16)    # marks the hub's own calls to itself (MCP over HTTP)
        self.admin_token = os.environ.get("HUB_ADMIN_TOKEN") or None   # if set, needed to change ledger settings
        self.ledger = audit.Ledger(store.db_path.parent / "audit.sqlite3", store, background=True)
        if reaper:
            threading.Thread(target=self._reaper, daemon=True, name="reaper").start()
        if scheduler:
            threading.Thread(target=self._scheduler, daemon=True, name="scheduler").start()

    def reap_lost_tasks(self, agent_grace: float = 120.0, offline_after: float = 600.0) -> list[str]:
        """A running task is 'lost' when its agent heartbeats as idle on something else, or has been
        offline for a long time (runner restart, hub restart mid-claim, machine reboot)."""
        lost = []
        now = time.time()
        for task in self.store.list_tasks(status="running", limit=500):
            agent = self.store.get_agent(task["agent"])
            started = task.get("started_at") or ""
            try:
                age = now - datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp()
            except ValueError:
                age = 0
            if age < agent_grace:
                continue
            reason = None
            if agent is None or now - agent["last_seen"] > offline_after:
                reason = "agent offline"
            elif now - agent["last_seen"] < 90 and agent["status"] == "idle" and agent.get("current_task") != task["id"]:
                reason = "agent idle without this task"
            if reason:
                t = self.store.requeue_task(task["id"], reason)
                self.store.add_message(actor="hub", role="system", task_id=task["id"], run_id=task.get("run_id"),
                                       content=f"タスクを回収: {reason} → {t['status']}")
                if t["status"] == "failed":
                    self.orch.on_task_finished(t)
                lost.append(task["id"])
        return lost

    def _reaper(self) -> None:
        while True:
            time.sleep(60)
            try:
                self.reap_lost_tasks()
            except Exception as e:  # noqa: BLE001
                print(f"reaper error: {e}", flush=True)

    def run_schedule(self, sch: dict[str, Any]) -> dict[str, Any]:
        """Start a run for a schedule, injecting schedule_id + notify into the spec."""
        spec = {**(sch.get("spec") or {}), "schedule_id": sch["id"], "notify": sch.get("notify") or "on_report"}
        run = self.orch.start(sch["recipe"], sch.get("project") or "default", sch["title"], spec, created_by="schedule")
        self.store.set_schedule_last_run(sch["id"], run["id"])
        return run

    def _tick_schedules(self) -> None:
        # claim_due_schedules already advanced next_at for every due row; handle each schedule
        # independently so one bad schedule (e.g. unknown recipe) can't skip the rest of the batch.
        for sch in self.store.claim_due_schedules(now_iso()):
            try:
                last = sch.get("last_run_id")
                if last:
                    prev = self.store.get_run(last)
                    if prev and prev["status"] == "running":
                        self.store.add_message(actor="hub", role="system", run_id=last,
                                               content=f"スケジュール '{sch['title']}' はまだ前回の run が実行中のためスキップ")
                        continue
                run = self.run_schedule(sch)
                self.store.add_message(actor="hub", role="system", run_id=run["id"],
                                       content=f"スケジュール '{sch['title']}' から起動 (recipe={sch['recipe']})")
            except Exception as e:  # noqa: BLE001 - never let one schedule break the tick
                print(f"schedule {sch.get('id')} failed: {e}", flush=True)

    def _scheduler(self) -> None:
        while True:
            time.sleep(30)
            try:
                self._tick_schedules()
                self.ledger.tick()
                day = now_iso()[:10]
                if self._last_prune_day != day:
                    self._last_prune_day = day
                    self.store.prune_old(days=14)
            except Exception as e:  # noqa: BLE001
                print(f"scheduler error: {e}", flush=True)

    def _on_event(self, event: dict[str, Any]) -> None:
        run_id = None
        for key in ("run", "task", "message", "artifact"):
            if key in event:
                run_id = event[key].get("run_id") or (event[key].get("id") if key == "run" else None)
                break
        for want, q in list(self.subscribers):
            if want is None or want == run_id:
                try:
                    q.put_nowait(event)
                except queue.Full:
                    pass
        if event["event"] == "task":
            with self.wakeup:
                self.wakeup.notify_all()
        if event["event"] == "run":
            self._maybe_notify(event["run"])

    def _maybe_notify(self, run: dict[str, Any]) -> None:
        """Emit a notification only on the transition into done/failed, honoring run.spec.notify policy."""
        rid, status = run.get("id"), run.get("status")
        if not rid or status not in ("done", "failed"):
            return
        if self._notify_status.get(rid) == status:
            return
        self._notify_status[rid] = status
        policy = (run.get("spec") or {}).get("notify") or "always"
        if policy == "on_failure" and status != "failed":
            return
        if policy == "on_report":
            obj = league.parse_json_block(run.get("summary") or "", "notify")
            if not (obj and obj.get("notify") is True):  # parse_json_block returns the dict, truthy even for {"notify": false}
                return
        self.notifier.emit(run)


class Handler(BaseHTTPRequestHandler):
    hub: Hub  # injected via server
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        if os.environ.get("HUB_LOG"):
            if self.hub.oauth is not None and args and isinstance(args[0], str):
                # OAuth がオンの間は、どの道の query も access log に残さない（state・PKCE・誤って query に付いたトークン）
                args = (re.sub(r"\?\S*", "?…", args[0]),) + args[1:]
            super().log_message(fmt, *args)

    # -- plumbing -----------------------------------------------------------
    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        url = urlsplit(self.path)
        path, query = url.path, parse_qs(url.query)
        oa = self.hub.oauth
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            if oa is None:
                raise                           # OAuth がオフの間は今まで通り
            self.close_connection = True
            return self._json({"error": "bad Content-Length"}, 400)
        if oa is not None and oa.is_public_path(path):
            # repeated OAuth parameters must be seen as repeated, blank or not
            return self._oauth_public(oa, method, path, parse_qs(url.query, keep_blank_values=True), n)
        self._raw_body = self.rfile.read(n) if n > 0 else b""
        try:
            if not self._authorized(method, path, query):
                if oa is not None and path == "/mcp":
                    # tell OAuth clients where to start (RFC 9728); same status and body as before
                    return self._json({"error": "unauthorized"}, 401, {"WWW-Authenticate": oa.www_authenticate(
                        invalid_token=bool(self.headers.get("Authorization")))})
                raise ApiError(401, "unauthorized")
            if path == "/mcp":
                self._mcp(method)
            elif path.startswith("/api/"):
                self._api(method, path, query)
            elif method == "GET":
                self._html(path, query)
            else:
                raise ApiError(404, "not found")
        except ApiError as e:
            self._json({"error": e.message}, e.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    def _authorized(self, method: str, path: str, query: dict) -> bool:
        hub = self.hub
        if path in ("/api/health",):
            return True
        presented = None
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            presented = auth[7:].strip()
        presented = presented or self.headers.get("X-Hub-Token") or (query.get("token") or [None])[0]
        is_read = method == "GET" or path == "/api/stream"
        if hub.token is None:
            return True
        if presented == hub.token:
            return True
        if path == "/mcp" and hub.mcp_token and presented == hub.mcp_token:
            return True
        if path == "/mcp" and hub.oauth is not None and auth.lower().startswith("bearer ") \
                and hub.oauth.check_access(auth[7:].strip()):
            return True     # OAuth access token: header only, POST /mcp only — same reach as HUB_MCP_TOKEN
        if is_read and hub.read_token and presented == hub.read_token:
            return True
        return False

    def _body(self) -> dict[str, Any]:
        raw = getattr(self, "_raw_body", b"")
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as e:
            raise ApiError(400, f"invalid json: {e}")
        if not isinstance(data, dict):
            raise ApiError(400, "body must be an object")
        return data

    def _json(self, value: Any, status: int = 200, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _raw(self, body: bytes, ctype: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _empty(self, status: int, **headers: str) -> None:
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # -- OAuth for /mcp (only reachable when Hub.oauth is set) -----------------
    def _oauth_public(self, oa: oauth_mod.OAuth, method: str, path: str, query: dict, n: int) -> None:
        """Discovery, client registration, consent page and token endpoint: no bearer token, small bodies only."""
        refuse = lambda code: (code, {"Content-Type": "application/json; charset=utf-8"}, b'{"error": "invalid_request"}')  # noqa: E731
        try:
            raw = b""
            if n > oauth_mod.MAX_BODY:
                self.close_connection = True    # the body stays unread
                status, headers, body = refuse(413)
            elif self.headers.get("Transfer-Encoding") is not None or len(lengths := self.headers.get_all("Content-Length") or []) > 1 \
                    or any(not re.fullmatch(r"[0-9]+", v.strip()) for v in lengths) \
                    or len(raw := self.rfile.read(n) if n > 0 else b"") != n:
                self.close_connection = True    # framing we do not understand, or a body cut short: act on nothing
                status, headers, body = refuse(400)
            else:
                try:
                    status, headers, body = oa.handle(method, path, query, raw)
                except Exception as e:  # noqa: BLE001 - never echo internals on the public side
                    try:
                        print(f"oauth: 内部エラー {type(e).__name__}", flush=True)
                    except OSError:
                        pass
                    status, headers, body = 500, {"Content-Type": "application/json; charset=utf-8"}, b'{"error": "server_error"}'
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _oauth_admin(self, method: str, path: str) -> None:
        """Owner side (hubctl oauth-*). Reached through /api, so the write token (read token for the list) is needed."""
        oa = self.hub.oauth
        assert oa is not None                   # _api routes here only while OAuth is on
        if path == "/api/oauth/passcode" and method == "POST":
            return self._json(oa.issue_passcode(), 201)
        if path == "/api/oauth/grants" and method == "GET":
            return self._json({"grants": oa.list_grants(), "resource": oa.mcp_url})
        if (mm := re.fullmatch(r"/api/oauth/grants/([A-Za-z0-9_]+)/revoke", path)) and method == "POST":
            return self._json({"revoked": oa.revoke(mm.group(1))})
        raise ApiError(404, f"no route {method} {path}")

    # -- MCP over HTTP (Streamable HTTP, stateless, JSON responses) ----------
    def _mcp(self, method: str) -> None:
        """Same tools as bin/hub-mcp, served at POST /mcp for remote MCP clients (Grok の Connect Apps など).
        No server-initiated stream: GET answers 405, DELETE (session close) 405 since there are no sessions."""
        if method != "POST":
            return self._empty(405, Allow="POST")
        raw = getattr(self, "_raw_body", b"")
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            return self._json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"parse error: {e}"}}, 400)
        msgs = data if isinstance(data, list) else [data]
        if not msgs or any(not isinstance(m, dict) for m in msgs):
            return self._json({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}, 400)
        port = self.server.server_address[1]
        client = HubClient(url=f"http://127.0.0.1:{port}", token=self.hub.token, headers=self._mcp_headers())
        out = [r for r in (self._mcp_one(m, client) for m in msgs) if r is not None]
        if not out:
            return self._empty(202)
        return self._json(out if isinstance(data, list) else out[0])

    def _mcp_headers(self) -> dict[str, str]:
        return {}

    def _mcp_one(self, msg: dict[str, Any], client: HubClient) -> dict[str, Any] | None:
        return mcp_server.handle(msg, max_wait=self.hub.mcp_max_wait, client=client)

    # -- HTML ---------------------------------------------------------------
    def _html(self, path: str, query: dict) -> None:
        if path == "/" or path.startswith("/runs/") or path.startswith("/projects/"):
            self._raw(ui.INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
        else:
            raise ApiError(404, "not found")

    # -- API ----------------------------------------------------------------
    def _api(self, method: str, path: str, query: dict) -> None:
        st = self.hub.store
        q1 = lambda k, d=None: (query.get(k) or [d])[0]  # noqa: E731
        m = lambda pat: re.fullmatch(pat, path)  # noqa: E731

        if path == "/api/health":
            return self._json({"ok": True, "time": time.time()})
        if self.hub.oauth is not None and path.startswith("/api/oauth/"):
            return self._oauth_admin(method, path)
        if path == "/api/projects" and method == "GET":
            return self._json({"projects": st.list_projects()})
        if path == "/api/projects" and method == "POST":
            b = self._body()
            if not b.get("name"):
                raise ApiError(400, "missing name")
            return self._json({"project": st.ensure_project(b["name"], b.get("title"), b.get("description", ""))})
        if path == "/api/agents" and method == "GET":
            return self._json({"agents": st.list_agents()})
        if path == "/api/agents/heartbeat" and method == "POST":
            b = self._body()
            if not b.get("name"):
                raise ApiError(400, "missing name")
            return self._json({"agent": st.heartbeat(b["name"], b.get("kind", "unknown"), b.get("host", ""),
                                                     b.get("status", "idle"), b.get("current_task"), b.get("meta"))})

        if (mm := m(r"/api/agents/([^/]+)/delete")) and method == "POST":
            from urllib.parse import unquote
            ok = st.delete_agent(unquote(mm.group(1)))
            st.emit("agent", {"agent": {"name": unquote(mm.group(1)), "deleted": True}})
            return self._json({"deleted": ok})

        if path == "/api/leaderboard" and method == "GET":
            runs = st.list_runs(limit=1000)
            return self._json({"leaderboard": league.leaderboard(runs), "categories": league.CATEGORIES,
                               "categories_ja": league.CATEGORY_JA})
        if path == "/api/recommend" and method in ("GET", "POST"):
            b = self._body() if method == "POST" else {}
            prompt = b.get("prompt") or q1("prompt", "") or ""
            category = b.get("category") or q1("category") or league.guess_category(prompt)
            k = int(b.get("k") or q1("k", 3))
            online = [a for a in st.list_agents() if a["online"] and a["kind"] != "fake"]
            board = league.leaderboard(st.list_runs(limit=1000))
            return self._json({"recommend": league.recommend(board, category, online, k)})

        if path == "/api/runs" and method == "POST":
            b = self._body()
            for k in ("recipe", "title", "spec"):
                if k not in b:
                    raise ApiError(400, f"missing {k}")
            try:
                run = self.hub.orch.start(b["recipe"], b.get("project") or "default", b["title"], b["spec"],
                                          b.get("created_by", ""))
            except (ValueError, KeyError) as e:
                raise ApiError(400, str(e))
            return self._json({"run": run}, 201)
        if path == "/api/runs" and method == "GET":
            runs = st.list_runs(q1("project"), int(q1("limit", 50)))
            if q1("parent"):
                runs = [r for r in runs if r["spec"].get("parent_run") == q1("parent")]
            return self._json({"runs": runs})
        if (mm := m(r"/api/runs/([^/]+)")) and method == "GET":
            run = st.run_detail(mm.group(1))
            if not run:
                raise ApiError(404, "run not found")
            return self._json({"run": run})
        if (mm := m(r"/api/runs/([^/]+)/messages")) and method == "GET":
            return self._json({"messages": st.list_messages(run_id=mm.group(1), after_id=int(q1("after", 0)),
                                                            limit=int(q1("limit", 5000)))})
        if (mm := m(r"/api/runs/([^/]+)/cancel")) and method == "POST":
            return self._json({"run": self.hub.orch.cancel(mm.group(1))})

        if path == "/api/tasks" and method == "POST":
            b = self._body()
            for k in ("prompt", "agent"):
                if not b.get(k):
                    raise ApiError(400, f"missing {k}")
            task = st.create_task(b.get("project") or "default", b.get("title") or b["prompt"][:60], b["prompt"],
                                  b["agent"], workdir=b.get("workdir"), meta=b.get("meta"))
            return self._json({"task": task}, 201)
        if path == "/api/tasks" and method == "GET":
            return self._json({"tasks": st.list_tasks(run_id=q1("run_id"), status=q1("status"), agent=q1("agent"),
                                                      project=q1("project"), limit=int(q1("limit", 100)))})
        if path == "/api/tasks/claim" and method == "POST":
            b = self._body()
            agents, who = list(b.get("agents") or []), b.get("claimed_by", "runner")
            deadline = time.time() + min(float(b.get("wait", 0)), 55.0)
            while True:
                task = st.claim_next(agents, who)
                if task or time.time() >= deadline:
                    return self._json({"task": task})
                with self.hub.wakeup:
                    self.hub.wakeup.wait(timeout=max(0.05, min(5.0, deadline - time.time())))
        if (mm := m(r"/api/tasks/([^/]+)")) and method == "GET":
            task = st.get_task(mm.group(1))
            if not task:
                raise ApiError(404, "task not found")
            task["messages"] = st.list_messages(task_id=task["id"])
            return self._json({"task": task})
        if (mm := m(r"/api/tasks/([^/]+)/finish")) and method == "POST":
            b = self._body()
            try:
                task = st.finish_task(mm.group(1), b.get("status", "done"), b.get("result"), b.get("error"),
                                      b.get("meta"), claimed_by=b.get("claimed_by"))
            except KeyError:
                raise ApiError(404, "task not found")
            self.hub.orch.on_task_finished(task)
            return self._json({"task": task})

        if path == "/api/messages" and method == "POST":
            b = self._body()
            items = b.get("items") or [b]
            out = [st.add_message(task_id=it.get("task_id"), run_id=it.get("run_id"), actor=it.get("actor", "?"),
                                  role=it.get("role", "assistant"), content=it.get("content", ""), data=it.get("data"),
                                  ts=it.get("ts")) for it in items]
            return self._json({"count": len(out), "last_id": out[-1]["id"] if out else None}, 201)

        if path == "/api/artifacts" and method == "POST":
            b = self._body()
            art = st.add_artifact(kind=b.get("kind", "file"), name=b.get("name", "artifact"), content=b.get("content", ""),
                                  summary=b.get("summary", ""), task_id=b.get("task_id"), run_id=b.get("run_id"))
            return self._json({"artifact": art}, 201)
        if (mm := m(r"/api/artifacts/([^/]+)/content")) and method == "GET":
            art = st.get_artifact(mm.group(1))
            if not art:
                raise ApiError(404, "artifact not found")
            return self._raw(Path(art["path"]).read_bytes(), "text/plain; charset=utf-8")

        if path == "/api/schedules" and method == "GET":
            return self._json({"schedules": st.list_schedules()})
        if path == "/api/schedules" and method == "POST":
            b = self._body()
            for k in ("title", "recipe", "interval_sec"):
                if k not in b:
                    raise ApiError(400, f"missing {k}")
            if b["recipe"] not in ("single", "parallel", "review_panel", "team"):
                raise ApiError(400, f"unknown recipe: {b['recipe']}")
            try:
                interval = int(b["interval_sec"])
            except (TypeError, ValueError):
                raise ApiError(400, "interval_sec must be an integer")
            if interval <= 0:
                raise ApiError(400, "interval_sec must be positive")
            spec = b.get("spec")
            if spec is not None and not isinstance(spec, dict):
                raise ApiError(400, "spec must be an object")
            notify = b.get("notify", "on_report")
            if notify not in ("always", "on_failure", "on_report"):
                raise ApiError(400, "notify must be always/on_failure/on_report")
            sch = st.create_schedule(b.get("project") or "default", b["title"], b["recipe"], interval,
                                     spec=spec, notify=notify)
            return self._json({"schedule": sch}, 201)
        if (mm := m(r"/api/schedules/([^/]+)/toggle")) and method == "POST":
            sch = st.toggle_schedule(mm.group(1))
            if not sch:
                raise ApiError(404, "schedule not found")
            return self._json({"schedule": sch})
        if (mm := m(r"/api/schedules/([^/]+)/run_now")) and method == "POST":
            sch = st.get_schedule(mm.group(1))
            if not sch:
                raise ApiError(404, "schedule not found")
            try:
                run = self.hub.run_schedule(sch)
            except (ValueError, KeyError) as e:
                raise ApiError(400, str(e))
            return self._json({"run": run}, 201)
        if (mm := m(r"/api/schedules/([^/]+)/delete")) and method == "POST":
            return self._json({"deleted": st.delete_schedule(mm.group(1))})

        if path == "/api/stream" and method == "GET":
            return self._sse(q1("run_id"))
        raise ApiError(404, f"no route {method} {path}")

    # -- SSE ----------------------------------------------------------------
    def _sse(self, run_id: str | None) -> None:
        q: queue.Queue = queue.Queue(maxsize=1000)
        self.hub.subscribers.append((run_id, q))
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    ev = q.get(timeout=15)
                    payload = json.dumps(ev, ensure_ascii=False)
                    self.wfile.write(f"event: {ev['event']}\ndata: {payload}\n\n".encode("utf-8"))
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                self.hub.subscribers.remove((run_id, q))
            except ValueError:
                pass


def make_server(host: str, port: int, hub: Hub) -> ThreadingHTTPServer:
    from .flow_http import FlowHandler     # Handler + the flow ledger's hooks, pages and /api/audit routes
    handler = type("HubHandler", (FlowHandler,), {"hub": hub})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def main() -> None:
    load_dotenv()
    host = os.environ.get("HUB_HOST", "127.0.0.1")
    port = int(os.environ.get("PORT") or os.environ.get("HUB_PORT") or 8765)
    data_dir = Path(os.environ.get("HUB_DATA_DIR") or Path.home() / ".agent-hub").expanduser()
    store = Store(data_dir / "hub.sqlite3", data_dir / "artifacts")
    notifier = Notifier(os.environ.get("HUB_PUBLIC_URL"), os.environ.get("HUB_NTFY_URL"))
    hub = Hub(store, os.environ.get("HUB_TOKEN"), os.environ.get("HUB_READ_TOKEN"), notifier=notifier,
              mcp_token=os.environ.get("HUB_MCP_TOKEN"), mcp_max_wait=float(os.environ.get("HUB_MCP_MAX_WAIT") or 45),
              mcp_oauth_url=os.environ.get("HUB_MCP_OAUTH_URL"))
    srv = make_server(host, port, hub)
    print(f"agent-hub listening on http://{host}:{port}  (data: {data_dir}, auth: {'token' if hub.token else 'OPEN'})", flush=True)
    if hub.oauth is not None:
        print("oauth: /mcp の OAuth はオン（Bearer の鍵もそのまま通る）", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
