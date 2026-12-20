"""Flow ledger: an append-only, hash-chained record of everything that passes through the hub.

One row per event (who -> whom, what kind, how many bytes / tokens each way, how long, how it ended).
Bodies are never stored here: only their size and SHA-256. Rows are chained (each row carries the hash
of the previous one), so a rewritten, removed or reordered row is found by `verify()`.

The ledger lives in its own SQLite file (audit.sqlite3 next to hub.sqlite3) with its own connection and
lock. It hooks into the hub in two places only:
  * `Store.listeners` - every run / task / message / artifact / agent / schedule change, whatever route
    caused it (HTTP, MCP, scheduler, reaper), becomes a row;
  * the HTTP handler - sets the per-request caller context, and records refused requests and MCP calls.

There is no API or tool that edits or deletes rows. See docs/audit.md for what this does NOT protect
against (anyone who can write the file can rebuild the chain) and the second line of defence (witness).
"""
from __future__ import annotations

import hashlib
import hmac
import atexit
import json
import queue
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .util import dumps, loads, now_iso

GENESIS = "0" * 64

# Columns covered by the row hash, in this order (never reorder: it would break every stored hash).
FIELDS = ("seq", "ts", "kind", "src", "src_kind", "dst", "dst_host", "via", "cred", "remote", "verified",
          "run_id", "task_id", "recipe", "step", "outcome", "req_bytes", "req_tokens", "req_sha256",
          "res_bytes", "res_tokens", "res_sha256", "cost_usd", "duration_ms", "detail")

_COLS = """
  seq INTEGER PRIMARY KEY, ts TEXT NOT NULL, kind TEXT NOT NULL,
  src TEXT NOT NULL DEFAULT '', src_kind TEXT NOT NULL DEFAULT '', dst TEXT NOT NULL DEFAULT '',
  dst_host TEXT NOT NULL DEFAULT '', via TEXT NOT NULL DEFAULT '', cred TEXT NOT NULL DEFAULT '',
  remote TEXT NOT NULL DEFAULT '', verified INTEGER NOT NULL DEFAULT 0,
  run_id TEXT, task_id TEXT, recipe TEXT NOT NULL DEFAULT '', step TEXT NOT NULL DEFAULT '',
  outcome TEXT NOT NULL DEFAULT '',
  req_bytes INTEGER, req_tokens INTEGER, req_sha256 TEXT,
  res_bytes INTEGER, res_tokens INTEGER, res_sha256 TEXT,
  cost_usd REAL, duration_ms INTEGER, detail TEXT NOT NULL DEFAULT '{}'
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS flow_ledger ({_COLS}, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_flow_ts ON flow_ledger(ts);
CREATE INDEX IF NOT EXISTS idx_flow_run ON flow_ledger(run_id, kind);
CREATE INDEX IF NOT EXISTS idx_flow_task ON flow_ledger(task_id, kind);
CREATE TABLE IF NOT EXISTS flow_backfill ({_COLS});
CREATE INDEX IF NOT EXISTS idx_backfill_ts ON flow_backfill(ts);
CREATE TABLE IF NOT EXISTS flow_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS flow_no_update BEFORE UPDATE ON flow_ledger
BEGIN SELECT RAISE(ABORT, 'flow_ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS flow_no_delete BEFORE DELETE ON flow_ledger
WHEN OLD.seq > COALESCE((SELECT CAST(value AS INTEGER) FROM flow_meta WHERE key='pruned_through'), 0)
BEGIN SELECT RAISE(ABORT, 'flow_ledger is append-only'); END;
"""

# Rows written even while recording is switched off (the switch itself, refusals, the ledger's own care).
PENDING_BYTES_MAX = 256 * 1024 * 1024   # bodies waiting to be hashed by the writer; above this they are hashed inline

ALWAYS = ("settings.change", "auth.denied", "api.rejected", "audit.prune", "audit.alarm")
# Successful writes that are expected to leave no row of their own (polling, lines of a running task that are
# counted on its task.finish row, the ledger's own routes). Every other write without a row gets `api.write`.
QUIET_WRITES = ("/api/agents/heartbeat", "/api/tasks/claim", "/api/messages", "/api/audit/verify", "/api/audit/settings")

DEFAULTS: dict[str, Any] = {
    "recording": True,
    "retention_days": 0,            # 0 = keep forever
    "verify_interval_min": 60,
    "read_summary_min": 60,
    "flag_chain_depth": 2,          # agent -> agent -> agent
    "flag_burst_count": 20,
    "flag_burst_window_sec": 600,
    "flag_size_factor": 10,         # x the usual (median) size for that receiver
    "flag_size_min_bytes": 50_000,
    "flag_size_abs_bytes": 1_000_000,
    "flag_night_start": 1,          # local hour, inclusive
    "flag_night_end": 6,            # local hour, exclusive
}
MIN_RETENTION_DAYS = 30
_RANGES: dict[str, tuple[int, int]] = {
    "retention_days": (0, 36500), "verify_interval_min": (1, 10080), "read_summary_min": (1, 1440),
    "flag_chain_depth": (1, 50), "flag_burst_count": (2, 100000), "flag_burst_window_sec": (10, 86400),
    "flag_size_factor": (2, 10000), "flag_size_min_bytes": (0, 10**12), "flag_size_abs_bytes": (1, 10**12),
    "flag_night_start": (0, 23), "flag_night_end": (0, 24),
}

_CLEAN = re.compile(r"[^\w@.:/+\- ]", re.UNICODE)
_ID_SEG = re.compile(r"^(?:run|task|art|sch)_[0-9a-f]+$")
_KNOWN_ROOTS = ("projects", "agents", "leaderboard", "recommend", "runs", "tasks", "messages", "artifacts",
                "schedules", "stream", "audit", "oauth")


def clean(text: Any, limit: int = 64) -> str:
    """A self-declared name as it is safe to store and show: no control or markup characters, bounded."""
    return _CLEAN.sub("", str(text or ""))[:limit].strip()


def path_class(path: str) -> str:
    """'/api/runs/run_ab12/cancel' -> '/api/runs/{id}/cancel'. Unknown paths collapse to one bucket, so
    whatever a stranger types into the URL never reaches the ledger."""
    if path in ("/mcp", "/", "/flow", "/settings"):
        return path
    parts = path.split("/")
    if len(parts) < 3 or parts[1] != "api" or parts[2] not in _KNOWN_ROOTS:
        return "/(other)"
    out = []
    for i, p in enumerate(parts[:6]):
        if i <= 2:
            out.append(p)
        elif _ID_SEG.match(p) or (parts[2] in ("agents", "oauth") and i == 3 and p not in ("heartbeat", "grants", "passcode")) \
                or (i == 4 and parts[3] == "grants"):
            out.append("{id}")
        elif re.fullmatch(r"[a-z_]{1,24}", p):
            out.append(p)
        else:
            out.append("{id}")
    return "/".join(out)


def measure(text: Any) -> tuple[int | None, str | None]:
    """(bytes, sha256) of a body. None for a missing body."""
    if text is None:
        return None, None
    raw = text if isinstance(text, bytes) else str(text).encode("utf-8", "replace")
    return len(raw), hashlib.sha256(raw).hexdigest()


def usage_numbers(usage: Any) -> tuple[int | None, int | None, float | None]:
    """(model input tokens, output tokens, cost) from the differently shaped usage objects of the adapters."""
    u = usage if isinstance(usage, dict) else {}
    inner = u.get("usage") if isinstance(u.get("usage"), dict) else {}

    def pick(*keys: str) -> int | None:
        for d in (u, inner):
            for k in keys:
                v = d.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    return int(v)
        return None

    tin = pick("input_tokens", "prompt_tokens")
    if tin is not None:
        for d in (u, inner):  # Claude reports cached input outside input_tokens
            if "cache_read_input_tokens" in d or "cache_creation_input_tokens" in d:
                try:
                    tin += int(d.get("cache_read_input_tokens") or 0) + int(d.get("cache_creation_input_tokens") or 0)
                except (TypeError, ValueError):
                    pass
                break
    cost = u.get("total_cost_usd")
    cost = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
    return tin, pick("output_tokens", "completion_tokens"), cost


def classify_name(name: str, agents: Any = ()) -> tuple[str, str, bool]:
    """(name, kind, verified=False) for a name the caller gave itself (X-Hub-Client header or created_by)."""
    name = clean(name) or "unknown"
    if name in ("web", "web-ui", "web-followup"):
        return ("web-ui", "human-ui", False)
    if name in agents:
        return (name, "agent", False)
    if name.startswith("runner@"):
        return (name, "runner", False)
    if name.startswith("hubctl"):
        return (name, "cli", False)
    if name == "schedule":
        return (name, "scheduler", False)
    if name.startswith(("mcp", "claude-code-mcp")):
        return (name, "mcp-client", False)
    return (name, "unknown" if name == "unknown" else "client", False)


def row_hash(prev_hash: str, row: dict[str, Any]) -> str:
    body = json.dumps([row.get(f) for f in FIELDS], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256((prev_hash + "\n" + body).encode("utf-8")).hexdigest()


def _ms_between(a: str | None, b: str | None) -> int | None:
    from datetime import datetime
    try:
        ta = datetime.fromisoformat((a or "").replace("Z", "+00:00"))
        tb = datetime.fromisoformat((b or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return max(0, int((tb - ta).total_seconds() * 1000))


# ---------------------------------------------------------------------------------------------------
# caller context (per request thread)
# ---------------------------------------------------------------------------------------------------
class Ctx:
    """Who is making the current request, as far as the hub can tell."""

    def __init__(self, *, via: str = "http-api", cred: str = "", remote: str = "", client: str = "",
                 parent_task: str = "", actor: str = "", internal: bool = False, ua: str = "", fwd: str = "",
                 method: str = "", path: str = "", forced: tuple[str, str, bool] | None = None):
        self.via, self.cred, self.remote, self.client = via, cred, remote, client
        self.parent_task, self.actor, self.internal, self.ua, self.fwd = parent_task, actor, internal, ua, fwd
        self.method, self.path, self.forced = method, path, forced
        self.cache: dict[str, Any] = {}
        self.rows = 0       # ledger rows this request has produced


_tls = threading.local()


def current() -> Ctx | None:
    return getattr(_tls, "ctx", None)


@contextmanager
def acting(ctx: Ctx | None) -> Iterator[None]:
    prev = getattr(_tls, "ctx", None)
    _tls.ctx = ctx
    try:
        yield
    finally:
        _tls.ctx = prev


def set_current(ctx: Ctx | None) -> None:
    _tls.ctx = ctx


def classify_credential(hub: Any, headers: Any, query: dict, path: str, authorized: bool) -> str:
    """Which key class the request showed. Never returns or stores the key itself."""
    presented = None
    auth = headers.get("Authorization", "") or ""
    if auth.lower().startswith("bearer "):
        presented = auth[7:].strip()
    presented = presented or headers.get("X-Hub-Token") or (query.get("token") or [None])[0]
    if hub.token is None:
        return "open"
    if not presented:
        return "no-key"
    same = lambda a: bool(a) and hmac.compare_digest(str(presented).encode(), str(a).encode())  # noqa: E731
    if same(hub.token):
        return "write-token"
    if same(getattr(hub, "mcp_token", None)):
        return "mcp-token"
    if same(getattr(hub, "read_token", None)):
        return "read-token"
    return "oauth" if authorized else "bad-key"   # anything else the hub accepted is an OAuth access token


def request_ctx(hub: Any, handler: Any, method: str, path: str, query: dict, authorized: bool) -> Ctx:
    h = handler.headers
    internal = hmac.compare_digest((h.get("X-Hub-Internal") or "").encode(), hub.internal_secret.encode())
    fwd = re.sub(r"[^0-9a-fA-F:., ]", "", (h.get("CF-Connecting-IP") or h.get("X-Forwarded-For") or ""))[:60]
    return Ctx(via="mcp-http" if (path == "/mcp" or internal) else "http-api",
               cred=clean(h.get("X-Hub-Cred"), 24) if internal else classify_credential(hub, h, query, path, authorized),
               remote=str(handler.client_address[0]) if handler.client_address else "",
               client=clean(h.get("X-Hub-Client")), parent_task=clean(h.get("X-Hub-Parent-Task"), 40),
               actor=clean(h.get("X-Hub-Actor")) if internal else "", internal=internal,
               ua=clean(h.get("User-Agent"), 80), fwd=fwd, method=method, path=path)


# ---------------------------------------------------------------------------------------------------
# the ledger
# ---------------------------------------------------------------------------------------------------
class Ledger:
    def __init__(self, path: str | Path, store: Any = None, background: bool = False):
        """background=True (the hub): rows are handed to one writer thread, so a request never waits for the
        ledger's lock or disk. Readers call flush() first, so they always see everything handed over."""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None, timeout=10)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)
        # look-ups from the request path use their own read-only connection: in WAL mode a reader never
        # waits for the writer, so a slow ledger disk cannot hold up the hub
        self._rlock = threading.Lock()
        self._rconn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False, timeout=2)
        self._rconn.row_factory = sqlite3.Row
        self.store = store
        self.errors = 0                 # rows that could not be written (shown in the UI; never raised)
        self.alarms = 0                 # times the stored head was not the one this process wrote last
        self._head: tuple[int, str] | None = None
        self._settings: dict[str, Any] | None = None
        self._runs: dict[str, dict[str, Any]] = {}      # run_id -> originator (cache of the run.start row)
        self._seen: set[str] = set()                    # task ids whose task.create is written
        self._origins: dict[str, dict[str, Any]] = {}   # task id (no run) -> who created it
        self._agents: dict[str, tuple[str, str]] = {}   # name -> (kind, host)
        self._schedules: dict[str, int] = {}            # id -> enabled
        self._throttle: dict[tuple, list] = {}          # refusal rows: key -> [last_written, pending, sample]
        self._reads: dict[tuple, dict[str, Any]] = {}   # read counters until the next summary row
        self._reads_since = time.time()
        self._last_verify_at = 0.0
        self._last_prune_day = ""
        self._pending_bytes = 0
        self._lost = 0                  # rows the writer had to give up on
        self._cnt = threading.Lock()        # read counters and refusal throttle (never held during ledger I/O)
        self._ev = threading.Lock()         # check-and-reserve of "this run / task already has its row"
        self._q: queue.Queue | None = None
        self._writer: threading.Thread | None = None
        if background:
            self._q = queue.Queue(maxsize=200_000)
            self._writer = threading.Thread(target=self._drain, daemon=True, name="flow-ledger")
            self._writer.start()
            atexit.register(self.shutdown)
        if store is not None:
            self.attach(store)

    # -- wiring ---------------------------------------------------------------------------------
    def attach(self, store: Any) -> None:
        self.store = store
        try:
            for a in store.list_agents():
                self._agents[a["name"]] = (a["kind"], a["host"])
            for s in store.list_schedules():
                self._schedules[s["id"]] = int(s["enabled"])
        except Exception:  # noqa: BLE001
            pass
        store.listeners.append(self.on_event)

    # -- settings -------------------------------------------------------------------------------
    def settings(self) -> dict[str, Any]:
        snap = self._settings       # read without the writer's lock: the request path must not wait for SQLite
        if snap is not None:
            return dict(snap)
        with self._lock:
            if self._settings is None:
                row = self._conn.execute("SELECT value FROM flow_meta WHERE key='settings'").fetchone()
                saved = loads(row["value"], {}) if row else {}
                self._settings = {**DEFAULTS, **{k: v for k, v in (saved or {}).items() if k in DEFAULTS}}
            return dict(self._settings)

    @staticmethod
    def validate_settings(changes: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in changes.items():
            if k not in DEFAULTS:
                raise ValueError(f"unknown setting: {clean(k)}")
            if k == "recording":
                if not isinstance(v, bool):
                    raise ValueError("recording must be true or false")
                out[k] = v
                continue
            if isinstance(v, bool) or not isinstance(v, int):
                raise ValueError(f"{k} must be an integer")
            lo, hi = _RANGES[k]
            if not lo <= v <= hi:
                raise ValueError(f"{k} must be between {lo} and {hi}")
            if k == "retention_days" and 0 < v < MIN_RETENTION_DAYS:
                raise ValueError(f"retention_days must be 0 (keep forever) or at least {MIN_RETENTION_DAYS}")
            out[k] = v
        return out

    def set_settings(self, changes: dict[str, Any], ctx: Ctx | None = None) -> dict[str, Any]:
        """Apply validated changes; every changed key becomes a ledger row (written before the switch flips,
        so turning recording off is itself on record)."""
        changes = self.validate_settings(changes)
        if "recording" in changes:
            self.flush_reads()      # close the read counters of the period that ends here
        if not self.flush():
            raise ValueError("the ledger is busy; nothing was changed")
        with self._lock:
            cur = self.settings()
            changed = {k: v for k, v in changes.items() if cur.get(k) != v}
            if not changed:
                return cur
            new = {**cur, **changed}
            name, kind, verified = self.identify(ctx)
            rows: list[dict[str, Any]] = []
            for k, v in changed.items():
                self.append("settings.change", ctx=ctx, src=name, src_kind=kind, verified=verified, dst="hub",
                            outcome="ok", detail={"key": k, "old": cur.get(k), "new": v}, hold=rows)
            if len(rows) != len(changed):
                raise ValueError("the ledger could not record this change, so it was not applied")
            try:
                # the rows and the new settings in one transaction: neither can exist without the other
                self._write(rows, meta={"settings": dumps(new)})
            except Exception as e:  # noqa: BLE001
                self.errors += 1
                raise ValueError(f"the ledger could not record this change, so it was not applied ({type(e).__name__})")
            self._settings = new
            return dict(new)

    # -- who --------------------------------------------------------------------------------------
    def identify(self, ctx: Ctx | None, declared: str = "") -> tuple[str, str, bool]:
        """(name, kind, verified). `verified` is True only when the hub itself is the source of the name;
        names taken from a header or from `created_by` are what the caller said about itself."""
        if ctx is None:
            return ("hub", "hub", True)
        if ctx.forced:
            return ctx.forced
        if ctx.internal:
            return (ctx.actor or f"mcp:{ctx.cred}", "mcp-client", False)
        if ctx.via == "mcp-http":
            return (f"mcp:{ctx.cred}", "mcp-client", False)
        name = ctx.client or clean(declared) or "unknown"
        if ctx.parent_task:
            t = self._task(ctx, ctx.parent_task)
            return ((t["agent"] if t else name), "agent", False)
        return classify_name(name, self._agents)

    def _task(self, ctx: Ctx | None, task_id: str) -> dict[str, Any] | None:
        cache = ctx.cache if ctx is not None else {}
        if task_id not in cache:
            try:
                cache[task_id] = self.store.get_task(task_id) if self.store is not None else None
            except Exception:  # noqa: BLE001
                cache[task_id] = None
        return cache[task_id]

    def _run_info(self, run_id: str | None, run: dict[str, Any] | None = None) -> dict[str, Any]:
        """Originator of a run: the cached run.start row, else the stored row, else what the run says."""
        if not run_id:
            return {"src": "unknown", "src_kind": "unknown", "verified": 0, "depth": 0, "recipe": ""}
        info = self._runs.get(run_id)
        if info:
            return info
        # not in memory: the run started before this process did (rows of this process are cached when they
        # are handed over, so there is no need to wait for the writer here)
        row = self._lookup("SELECT src,src_kind,verified,recipe,detail FROM flow_ledger "
                           "WHERE run_id=? AND kind='run.start' ORDER BY seq LIMIT 1", (run_id,))
        if row:
            info = {"src": row["src"], "src_kind": row["src_kind"], "verified": row["verified"],
                    "recipe": row["recipe"], "depth": int((loads(row["detail"], {}) or {}).get("depth") or 0),
                    "started": True, "stored": True}
        else:
            if run is None and self.store is not None:
                try:
                    run = self.store.get_run(run_id)
                except Exception:  # noqa: BLE001
                    run = None
            declared = (run or {}).get("created_by") or ""
            name, kind, _ = self.identify(Ctx(), declared)
            info = {"src": name, "src_kind": kind, "verified": 0, "depth": 0, "recipe": (run or {}).get("recipe") or "",
                    "stored": True}
        self._remember(self._runs, run_id, info)
        return self._runs.get(run_id, info)

    @staticmethod
    def _remember(cache: dict, key: str, value: Any, limit: int = 5000) -> None:
        """setdefault into a bounded cache: the oldest entries go first (never the whole cache at once)."""
        cache.setdefault(key, value)
        if len(cache) > limit:
            for k in list(cache)[:limit // 5]:
                if k != key:
                    cache.pop(k, None)

    def _lookup(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        try:
            with self._rlock:
                return self._rconn.execute(sql, args).fetchone()
        except sqlite3.Error:
            return None

    def _task_origin(self, t: dict[str, Any], ctx: Ctx | None) -> dict[str, Any]:
        """Who created a task that has no run. Kept from its task.create, so the claim and the result stay on
        the creator -> agent line (the runner that reports them is named in the row's detail)."""
        tid = t["id"]
        info = self._origins.get(tid)
        if info:
            return info
        if t["status"] == "queued" and t.get("created_at") == t.get("updated_at"):
            name, kind, verified = self.identify(ctx)
            info = {"src": name, "src_kind": kind, "verified": 1 if verified else 0, "depth": 0, "recipe": ""}
        else:
            row = self._lookup("SELECT src,src_kind,verified FROM flow_ledger WHERE task_id=? AND kind='task.create' "
                               "ORDER BY seq LIMIT 1", (tid,))
            info = {"src": row["src"], "src_kind": row["src_kind"], "verified": row["verified"], "depth": 0, "recipe": ""} \
                if row else {"src": "unknown", "src_kind": "unknown", "verified": 0, "depth": 0, "recipe": ""}
            if not row:
                return info     # not kept: its task.create may simply not have arrived yet (see _on_task)
        self._remember(self._origins, tid, info, 20000)
        return self._origins.get(tid, info)

    # -- writing ----------------------------------------------------------------------------------
    def _db_head(self) -> tuple[int, str]:
        row = self._conn.execute("SELECT seq,hash FROM flow_ledger ORDER BY seq DESC LIMIT 1").fetchone()
        if row:
            return (row["seq"], row["hash"])
        a = self.anchor()
        return (a["seq"], a["hash"]) if a else (0, GENESIS)

    def anchor(self) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT value FROM flow_meta WHERE key='anchor'").fetchone()
        return loads(row["value"], None) if row else None

    def _insert(self, head: tuple[int, str], row: dict[str, Any]) -> tuple[int, str]:
        row["seq"] = head[0] + 1
        h = row_hash(head[1], row)
        cols = FIELDS + ("prev_hash", "hash")
        self._conn.execute(f"INSERT INTO flow_ledger({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                           [row.get(f) for f in FIELDS] + [head[1], h])
        return (row["seq"], h)

    def append(self, kind: str, *, ctx: Ctx | None = None, src: str = "", src_kind: str = "", dst: str = "",
               dst_host: str = "", verified: Any = False, run_id: str | None = None, task_id: str | None = None,
               recipe: str = "", step: str = "", outcome: str = "", req: Any = None, res: Any = None,
               req_tokens: int | None = None, res_tokens: int | None = None, cost_usd: float | None = None,
               duration_ms: int | None = None, detail: dict[str, Any] | None = None, via: str | None = None,
               ts: str | None = None, direct: bool = False, hold: list | None = None) -> dict[str, Any] | None:
        """Write one row. `req` / `res` are bodies (measured and dropped) or ready (bytes, sha256) pairs.
        Never raises: a ledger problem must not break the hub (it is counted in `errors` instead)."""
        try:
            if kind not in ALWAYS and not self.settings().get("recording", True):
                return None
            # bodies are measured (size + SHA-256) by the writer thread: hashing a large body releases the GIL,
            # and with many request threads that turns into a queue of its own
            defer = self._q is not None and not direct and hold is None and self._pending_bytes < PENDING_BYTES_MAX
            rb, rs = req if isinstance(req, tuple) else ((None, None) if defer else measure(req))
            sb, ss = res if isinstance(res, tuple) else ((None, None) if defer else measure(res))
            det = {k: v for k, v in (detail or {}).items() if v not in (None, "", [], {})}
            if ctx is not None and ctx.fwd:
                det.setdefault("fwd", ctx.fwd)
            row = {"ts": ts or now_iso(), "kind": kind, "src": clean(src, 80), "src_kind": src_kind, "dst": clean(dst, 80),
                   "dst_host": clean(dst_host), "via": via if via is not None else (ctx.via if ctx is not None else "internal"),
                   "cred": ctx.cred if ctx is not None else "", "remote": ctx.remote if ctx is not None else "",
                   "verified": 1 if verified else 0, "run_id": run_id, "task_id": task_id, "recipe": recipe or "",
                   "step": step or "", "outcome": outcome, "req_bytes": rb, "req_tokens": req_tokens, "req_sha256": rs,
                   "res_bytes": sb, "res_tokens": res_tokens, "res_sha256": ss, "cost_usd": cost_usd,
                   "duration_ms": duration_ms, "detail": dumps(det)}
            for k in ("req_tokens", "res_tokens", "duration_ms"):
                if row[k] is not None:
                    row[k] = max(0, min(int(row[k]), 2**62))
            if ctx is not None:
                ctx.rows += 1
            if hold is not None:
                hold.append(row)    # the caller writes it (together with something else, in one transaction)
            elif defer:
                bodies = (None if isinstance(req, tuple) else req, None if isinstance(res, tuple) else res)
                row["_bodies"], row["_held"] = bodies, sum(len(b) for b in bodies if b is not None)
                self._pending_bytes += row["_held"]
                self._q.put_nowait(row)
            elif self._q is not None and not direct:
                self._q.put_nowait(row)     # over the memory budget: measured here, still written in order     # queue.Full (writer stuck for a very long time) is counted below
            else:
                self._write([row])
            return row
        except Exception as e:  # noqa: BLE001
            self.errors += 1
            print(f"audit: could not write a {kind} row: {type(e).__name__}: {e}", flush=True)
            return None

    def _write(self, rows: list[dict[str, Any]], meta: dict[str, str] | None = None) -> None:
        """Chain and insert rows in one transaction (the only place rows are written). `meta`: flow_meta
        values that must change together with these rows."""
        with self._lock:
            head = self._db_head()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if self._head is not None and head != self._head:
                    # the stored head is not the row this process wrote last: someone else touched the file
                    self.alarms += 1
                    alarm = {**{f: None for f in FIELDS}, "ts": now_iso(), "kind": "audit.alarm", "src": "hub",
                             "src_kind": "hub", "dst": "hub", "dst_host": "", "via": "internal", "cred": "", "remote": "",
                             "verified": 1, "recipe": "", "step": "", "outcome": "alarm",
                             "detail": dumps({"expected_seq": self._head[0], "expected_hash": self._head[1][:16],
                                              "found_seq": head[0], "found_hash": head[1][:16]})}
                    head = self._insert(head, alarm)
                for row in rows:
                    head = self._insert(head, row)
                for k, v in (meta or {}).items():
                    self._conn.execute("INSERT INTO flow_meta(key,value) VALUES(?,?) "
                                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
                self._conn.execute("COMMIT")
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            self._head = head

    def _drain(self) -> None:
        q = self._q
        while True:
            batch = [q.get()]
            try:
                while len(batch) < 500:
                    batch.append(q.get_nowait())
            except queue.Empty:
                pass
            rows = [r for r in batch if isinstance(r, dict)]
            for r in rows:
                try:
                    self._pending_bytes -= r.pop("_held", 0)
                    req, res = r.pop("_bodies", (None, None))
                    if req is not None:
                        r["req_bytes"], r["req_sha256"] = measure(req)
                    if res is not None:
                        r["res_bytes"], r["res_sha256"] = measure(res)
                except Exception:  # noqa: BLE001
                    pass
            try:
                if rows:
                    self._write(rows)
            except Exception:  # noqa: BLE001
                for r in rows:      # one bad row must not take the others with it: write them one by one, in order
                    try:
                        try:
                            self._write([r])
                        except sqlite3.OperationalError:
                            time.sleep(0.5)     # a busy or briefly unwritable file: once more before giving up
                            self._write([r])
                    except Exception as e:  # noqa: BLE001
                        self.errors += 1
                        self._lost += 1
                        print(f"audit: could not write a {r.get('kind')} row: {type(e).__name__}: {e}", flush=True)
            for item in batch:
                if isinstance(item, threading.Event):
                    item.set()      # flush() barrier: everything handed over before it is in the file
                q.task_done()
            if any(r is None for r in batch):
                return

    def flush(self, timeout: float = 30.0) -> bool:
        """Wait until every row handed over before this call is in the file (not for rows that arrive later).
        False = the writer did not get there in time, or had to give up on a row: what is read next may miss rows."""
        if self._q is None or self._writer is None or not self._writer.is_alive() \
                or threading.current_thread() is self._writer:
            return True
        mark, deadline, lost = threading.Event(), time.time() + timeout, self._lost
        try:
            self._q.put(mark, timeout=timeout)      # one deadline for getting in line and for being reached
        except queue.Full:
            return False
        # also False when a row handed over before this could not be written at all
        return mark.wait(max(0.0, deadline - time.time())) and self._lost == lost

    def shutdown(self) -> None:
        """On a normal exit: write out the read counters and the refusal counts still held in memory."""
        try:
            self.flush_reads()
            with self._cnt:
                due = [(k, st[2], st[1]) for k, st in self._throttle.items() if st[1]]
                for k, _, _ in due:
                    self._throttle[k][1] = 0
            for k, ctx, count in due:
                self._write_refusal(k, ctx, count)
            self.flush()
        except Exception:  # noqa: BLE001
            pass

    # -- store events -----------------------------------------------------------------------------
    def on_event(self, event: dict[str, Any]) -> None:
        try:
            fn = getattr(self, "_on_" + str(event.get("event")), None)
            if fn:
                fn(event, current())
        except Exception as e:  # noqa: BLE001
            self.errors += 1
            print(f"audit: event {event.get('event')} not recorded: {type(e).__name__}: {e}", flush=True)

    def _on_run(self, event: dict[str, Any], ctx: Ctx | None) -> None:
        run = event["run"]
        rid, status, spec = run["id"], run["status"], run.get("spec") or {}
        if status == "running":
            if run.get("created_at") != run.get("updated_at"):
                return
            with self._ev:
                # a run that was just created cannot have a row from before this process: memory is enough
                if rid in self._runs and self._runs[rid].get("started"):
                    return
                self._remember(self._runs, rid, {"src": "unknown", "src_kind": "unknown", "verified": 0, "depth": 0,
                                                 "recipe": run["recipe"]})
                self._runs[rid]["started"] = True
            if ctx is None and run.get("created_by") == "schedule":
                name, kind, verified = f"schedule:{clean(spec.get('schedule_id'), 40)}", "scheduler", True
            else:
                name, kind, verified = self.identify(ctx, run.get("created_by") or "")
            depth, det = 0, {}
            if ctx is not None and ctx.parent_task:
                pt = self._task(ctx, ctx.parent_task)
                det["parent_task"] = ctx.parent_task
                if pt and pt.get("run_id"):
                    det["parent_run"] = pt["run_id"]
                    depth = int(self._run_info(pt["run_id"]).get("depth") or 0) + 1
                else:
                    depth = 1
            elif kind == "agent":
                depth = 1       # an agent called, but did not say from which task
            if isinstance(spec.get("parent_run"), str):
                det["followup_of"] = clean(spec["parent_run"], 40)
            agents = spec.get("solvers") or spec.get("members") or spec.get("agents") or ([spec["agent"]] if spec.get("agent") else [])
            det.update({"depth": depth, "agents": [clean(a) for a in agents if isinstance(a, str)][:32],
                        "declared": clean(run.get("created_by")), "ua": ctx.ua if ctx is not None else "",
                        "schedule_id": clean(spec.get("schedule_id"), 40)})
            self._runs[rid].update({"src": name, "src_kind": kind, "verified": 1 if verified else 0, "depth": depth})
            self.append("run.start", ctx=ctx, src=name, src_kind=kind, verified=verified, dst="hub", run_id=rid,
                        recipe=run["recipe"], outcome="started", req=spec.get("prompt") if isinstance(spec.get("prompt"), str) else None,
                        detail=det)
            return
        info = self._run_info(rid, run)
        with self._ev:
            if info.get("finished"):
                return
            info["finished"] = True     # reserved here, so two finishes arriving together write one row
        # a run this process started is settled by the flag above; one from before it may already have its row
        if info.get("stored") and self._lookup("SELECT 1 FROM flow_ledger WHERE run_id=? AND kind='run.finish' LIMIT 1", (rid,)):
            return
        det = {}
        if status == "cancelled" and ctx is not None:
            det["cancelled_by"] = self.identify(ctx)[0]
        self.append("run.finish", ctx=ctx, src=info["src"], src_kind=info["src_kind"], verified=info["verified"], dst="hub",
                    run_id=rid, recipe=run["recipe"], outcome={"done": "ok"}.get(status, status),
                    res=run.get("summary") or None, duration_ms=_ms_between(run.get("created_at"), run.get("updated_at")),
                    detail=det)

    def _host(self, agent: str) -> str:
        return (self._agents.get(agent) or ("", ""))[1]

    def _on_task(self, event: dict[str, Any], ctx: Ctx | None) -> None:
        t = event["task"]
        if not t:
            return
        tid, status, meta = t["id"], t["status"], t.get("meta") or {}
        if t.get("run_id"):
            info = self._run_info(t["run_id"])
        else:
            if status == "queued" and t.get("created_at") == t.get("updated_at"):
                # the creation event is the authority on who created it - also when a runner was quick enough
                # for its claim to be delivered first (that claim row then says "unknown")
                self._origins.pop(tid, None)
            info = self._task_origin(t, ctx)
        common = dict(ctx=ctx, src=info["src"], src_kind=info["src_kind"], verified=info["verified"], dst=t["agent"],
                      run_id=t.get("run_id"), task_id=tid, recipe=info.get("recipe") or "", step=t.get("step") or "")
        if status == "queued":
            if int(meta.get("retries") or 0) > 0:
                self.append("task.requeue", **{**common, "src": "hub", "src_kind": "hub", "verified": True},
                            dst_host=self._host(t["agent"]), outcome="requeued",
                            detail={"retries": meta.get("retries"), "reason": clean(meta.get("last_reason"), 60)})
                return
            if t.get("created_at") != t.get("updated_at"):
                return
            with self._ev:
                if tid in self._seen:
                    return
                if len(self._seen) > 40000:
                    self._seen.clear()
                self._seen.add(tid)
            det: dict[str, Any] = {"model": clean(meta.get("model"), 48)}
            if t.get("run_id") and self.store is not None and (t.get("step") or "") not in ("run", "task"):
                # later phases of a recipe carry earlier answers: name whose (sizes stay on this row)
                up = sorted({x["agent"] for x in self.store.list_tasks(run_id=t["run_id"], limit=500)
                             if x["status"] == "done" and x["id"] != tid and x["agent"] != t["agent"]})
                det["upstream"] = up[:32]
            self.append("task.create", **common, dst_host=self._host(t["agent"]), outcome="queued", req=t.get("prompt"), detail=det)
        elif status == "running":
            who = clean(t.get("claimed_by"))
            self.append("task.claim", **common, dst_host=who.partition("@")[2] or self._host(t["agent"]), outcome="claimed",
                        req=t.get("prompt"), detail={"claimed_by": who})
        elif status in ("done", "failed", "cancelled"):
            tin, tout, cost = usage_numbers(meta.get("usage"))
            err = t.get("error") or ""
            refused = clean(meta.get("refused"), 40) or ("allow_remotes" if "allow_remotes" in err else "")
            outcome = "ok" if status == "done" else ("refused" if refused else status)
            dur = int(float(meta["duration_s"]) * 1000) if isinstance(meta.get("duration_s"), (int, float)) else \
                _ms_between(t.get("started_at"), t.get("finished_at"))
            det = {"exit_code": meta.get("exit_code"), "agent_kind": clean(meta.get("kind"), 24), "refused": refused,
                   "limit": bool((meta.get("usage") or {}).get("limit")) if isinstance(meta.get("usage"), dict) else None,
                   "error_bytes": len(err.encode("utf-8", "replace")) if err else None}
            if ctx is not None:
                det["by"] = self.identify(ctx)[0]
            if self.store is not None:
                try:
                    n, b = self.store.message_stats(tid)
                    det["transcript_msgs"], det["transcript_bytes"] = n, b
                except Exception:  # noqa: BLE001
                    pass
            self.append("task.finish", **common, dst_host=clean(meta.get("host")) or self._host(t["agent"]), outcome=outcome,
                        res=t.get("result") if t.get("result") is not None else (err or None),
                        req_tokens=tin, res_tokens=tout, cost_usd=cost, duration_ms=dur, detail=det)

    def _on_message(self, event: dict[str, Any], ctx: Ctx | None) -> None:
        # transcript lines of a running task are counted on its task.finish row; anything else posted from
        # outside (a line into a settled task, or into a run without a task) gets its own row
        if ctx is None or ctx.path != "/api/messages":
            return
        m = event["message"]
        task = self._task(ctx, m["task_id"]) if m.get("task_id") else None
        if task and task["status"] == "running":
            return
        name, kind, verified = self.identify(ctx)
        self.append("message.post", ctx=ctx, src=name, src_kind=kind, verified=verified,
                    dst=(task or {}).get("agent") or "hub", run_id=m.get("run_id"), task_id=m.get("task_id"),
                    outcome="ok", req=m.get("content") or "",
                    detail={"role": clean(m.get("role"), 24), "actor": clean(m.get("actor")),
                            "why": "task is not running" if task else "no task"})

    def _on_artifact(self, event: dict[str, Any], ctx: Ctx | None) -> None:
        a = event["artifact"]
        size = sha = None
        try:
            raw = Path(a["path"]).read_bytes()
            size, sha = measure(raw)
        except OSError:
            pass
        name, kind, verified = self.identify(ctx)
        self.append("artifact.add", ctx=ctx, src=name, src_kind=kind, verified=verified, dst="hub", run_id=a.get("run_id"),
                    task_id=a.get("task_id"), outcome="ok", req=(size, sha), detail={"artifact": a.get("id"), "kind": clean(a.get("kind"), 24)})

    def _on_agent(self, event: dict[str, Any], ctx: Ctx | None) -> None:
        a = event["agent"]
        name = a.get("name") or ""
        who, kind, verified = self.identify(ctx)
        if a.get("deleted"):
            self._agents.pop(name, None)
            self.append("agent.delete", ctx=ctx, src=who, src_kind=kind, verified=verified, dst=name, outcome="ok")
            return
        key = (a.get("kind") or "", a.get("host") or "")
        prev = self._agents.get(name)
        if prev == key:
            return
        self._agents[name] = key
        self.append("agent.seen", ctx=ctx, src=who, src_kind=kind, verified=verified, dst=name, dst_host=key[1], outcome="ok",
                    detail={"new": prev is None, "agent_kind": clean(key[0], 24),
                            "was": None if prev is None else f"{clean(prev[0], 24)}@{clean(prev[1])}"})

    def _on_schedule(self, event: dict[str, Any], ctx: Ctx | None) -> None:
        s = event["schedule"]
        sid = s.get("id") or ""
        who, kind, verified = self.identify(ctx)
        base = dict(ctx=ctx, src=who, src_kind=kind, verified=verified, dst="hub")
        if s.get("deleted"):
            self._schedules.pop(sid, None)
            self.append("schedule.change", **base, outcome="ok", detail={"schedule_id": sid, "action": "delete"})
            return
        enabled = int(s.get("enabled") or 0)
        prev = self._schedules.get(sid)
        if prev == enabled:
            return      # only last_run_id / next_at moved
        self._schedules[sid] = enabled
        spec = s.get("spec") or {}
        agents = spec.get("solvers") or spec.get("members") or spec.get("agents") or ([spec["agent"]] if spec.get("agent") else [])
        self.append("schedule.change", **base, outcome="ok", recipe=s.get("recipe") or "",
                    req=spec.get("prompt") if prev is None and isinstance(spec.get("prompt"), str) else None,
                    detail={"schedule_id": sid, "action": "create" if prev is None else ("enable" if enabled else "disable"),
                            "interval_sec": s.get("interval_sec"), "agents": [clean(x) for x in agents if isinstance(x, str)][:32]})

    # -- handler side: refusals, MCP calls, reads -------------------------------------------------
    def refused(self, ctx: Ctx, status: int) -> None:
        """A request the hub turned away (401 = no / wrong key, other 4xx on a write = rejected). At most one
        row a minute per (kind, address, key class, route); the rest is counted into the next row."""
        try:
            kind = "auth.denied" if status == 401 else "api.rejected"
            key = (kind, ctx.remote, ctx.cred, ctx.method, path_class(ctx.path), status)
            now = time.time()
            with self._cnt:
                if key not in self._throttle and len(self._throttle) >= 2000:
                    key = (kind, "(many)", "", "", "/(other)", status)
                st = self._throttle.setdefault(key, [0.0, 0, ctx])
                st[2] = ctx
                if now - st[0] < 60:
                    st[1] += 1
                    return
                count, st[0], st[1] = st[1] + 1, now, 0
            self._write_refusal(key, ctx, count)
        except Exception:  # noqa: BLE001
            self.errors += 1

    def _write_refusal(self, key: tuple, ctx: Ctx, count: int) -> None:
        kind, remote, cred, method, pclass, status = key
        name, skind, verified = self.identify(ctx)
        if kind == "auth.denied":
            name, skind = "unknown", "unknown"   # nothing a caller without the key says about itself is used
        self.append(kind, ctx=ctx, src=name, src_kind=skind, verified=verified, dst="hub",
                    outcome="refused", detail={"status": status, "method": method, "route": pclass, "count": count, "ua": ctx.ua})

    def mcp_call(self, ctx: Ctx, msg: dict[str, Any], response: dict[str, Any] | None, duration_ms: int) -> None:
        try:
            if msg.get("id") is None:
                return      # notifications carry nothing and get no answer
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            bad = response is not None and ("error" in response or bool((response.get("result") or {}).get("isError")))
            name, kind, verified = self.identify(ctx)
            rid, tid = args.get("run_id"), args.get("task_id")
            self.append("mcp.call", ctx=ctx, src=name, src_kind=kind, verified=verified, dst="hub",
                        run_id=clean(rid, 40) if isinstance(rid, str) else None,
                        task_id=clean(tid, 40) if isinstance(tid, str) else None,
                        outcome="failed" if bad else "ok", duration_ms=duration_ms,
                        req=json.dumps(params, ensure_ascii=False) if params else None,
                        res=json.dumps(response, ensure_ascii=False) if response is not None else None,
                        detail={"method": clean(msg.get("method"), 40), "tool": clean(params.get("name"), 40), "ua": ctx.ua})
        except Exception:  # noqa: BLE001
            self.errors += 1

    def unrecorded_write(self, ctx: Ctx, status: int, nbytes: int) -> None:
        """A write the hub answered with success but that produced no row of its own: a route without a store
        event (a new project, a recommendation query) or a result that changed nothing (the task was already
        settled, or belongs to another runner now). Size only; the body is not kept or hashed."""
        try:
            pclass = path_class(ctx.path)
            name, kind, verified = self.identify(ctx)
            ignored = pclass.endswith("/finish") or pclass.endswith("/cancel")
            tid = ctx.path.split("/")[3] if ignored and ctx.path.count("/") >= 4 else ""
            self.append("api.write", ctx=ctx, src=name, src_kind=kind, verified=verified, dst="hub",
                        task_id=tid if tid.startswith("task_") else None, run_id=tid if tid.startswith("run_") else None,
                        outcome="ignored" if ignored else "ok", req=(max(0, int(nbytes or 0)), None),
                        detail={"status": status, "method": ctx.method, "route": pclass, "ua": ctx.ua,
                                "why": "nothing changed (already settled, or not this caller's task)" if ignored else ""})
        except Exception:  # noqa: BLE001
            self.errors += 1

    def note_read(self, ctx: Ctx, nbytes: int, requests: int = 1) -> None:
        """Count an answered GET. Reads are summed per caller into one `read.summary` row per period
        (a row per read would bury everything else: runners and browsers poll all day)."""
        try:
            if ctx.internal or not self.settings().get("recording", True):
                return      # internal: already counted as the response of the mcp.call that caused it
            name, kind, _ = self.identify(ctx)
            key = (name, kind, ctx.cred, ctx.remote, ctx.via)
            pclass = path_class(ctx.path)
            with self._cnt:
                if key not in self._reads and len(self._reads) >= 500:
                    key = ("(many)", "unknown", "", "", ctx.via)
                st = self._reads.setdefault(key, {"n": 0, "bytes": 0, "routes": {}})
                st["n"] += requests
                st["bytes"] += int(nbytes or 0)
                r = st["routes"].setdefault(pclass if len(st["routes"]) < 12 or pclass in st["routes"] else "/(other)", [0, 0])
                r[0] += requests
                r[1] += int(nbytes or 0)
        except Exception:  # noqa: BLE001
            self.errors += 1

    def flush_reads(self) -> int:
        with self._cnt:
            reads, self._reads = self._reads, {}
            since, self._reads_since = self._reads_since, time.time()
        for (name, kind, cred, remote, via), st in reads.items():
            ctx = Ctx(via=via, cred=cred, remote=remote)
            self.append("read.summary", ctx=ctx, src=name, src_kind=kind, dst="hub", outcome="ok", res=(st["bytes"], None),
                        duration_ms=int((time.time() - since) * 1000),
                        detail={"requests": st["n"], "routes": {k: v for k, v in sorted(st["routes"].items(), key=lambda kv: -kv[1][1])[:8]}})
        return len(reads)

    # -- periodic care (called from the hub's scheduler thread) -----------------------------------
    def tick(self) -> None:
        try:
            now, s = time.time(), self.settings()
            with self._cnt:
                due = [(k, st[2], st[1]) for k, st in self._throttle.items() if st[1] and now - st[0] >= 60]
                for k, _, _ in due:
                    self._throttle[k][0], self._throttle[k][1] = now, 0
                for k in [k for k, st in self._throttle.items() if not st[1] and now - st[0] > 3600]:
                    del self._throttle[k]
            for k, ctx, count in due:
                self._write_refusal(k, ctx, count)
            if now - self._reads_since >= s["read_summary_min"] * 60:
                self.flush_reads()
            if now - self._last_verify_at >= s["verify_interval_min"] * 60:
                self.verify()
            day = now_iso()[:10]
            if s["retention_days"] and day != self._last_prune_day:
                self._last_prune_day = day
                self.prune()
        except Exception as e:  # noqa: BLE001
            self.errors += 1
            print(f"audit: tick failed: {type(e).__name__}: {e}", flush=True)

    # -- reading ----------------------------------------------------------------------------------
    def reader(self) -> sqlite3.Connection:
        self.flush()
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def head(self) -> dict[str, Any]:
        self.flush()
        with self._lock:
            seq, h = self._db_head()
            row = self._conn.execute("SELECT COUNT(*) AS n, MIN(seq) AS first, MAX(ts) AS ts FROM flow_ledger").fetchone()
        return {"seq": seq, "hash": h, "rows": row["n"], "first_seq": row["first"], "ts": row["ts"], "at": now_iso()}

    def verify(self, witness: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Walk the chain. Finds a changed row, a missing row and a moved row; with `witness` (heads saved
        elsewhere earlier: [{seq, hash}]) also a rebuilt chain or a cut-off tail."""
        flushed = self.flush()
        t0 = time.time()
        res = verify_file(self.path, witness)
        if not flushed:
            res["behind"] = True    # the writer still held rows when this ran: they are not covered
        res["ms"] = int((time.time() - t0) * 1000)
        res["alarms"], res["write_errors"] = self.alarms, self.errors
        self._last_verify_at = time.time()
        try:
            with self._lock:
                self._conn.execute("INSERT INTO flow_meta(key,value) VALUES('last_verify',?) "
                                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (dumps(res),))
        except sqlite3.Error:
            self.errors += 1
        return res

    def last_verify(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM flow_meta WHERE key='last_verify'").fetchone()
        return loads(row["value"], None) if row else None

    def prune(self, days: int | None = None) -> int:
        """Drop rows older than `days` from the start of the chain, leaving an anchor (seq + hash of the last
        dropped row) that the chain continues from. The prune itself is a row."""
        from .store import _iso_plus
        if not self.flush():
            return 0        # the writer is behind: try again on the next round
        with self._lock:
            if days is None:
                # the setting as it is now, read under the lock a settings change also takes: switching
                # retention off wins over a round that started before
                days = int(self.settings().get("retention_days") or 0)
            if days < MIN_RETENTION_DAYS:
                return 0
            cutoff = _iso_plus(now_iso(), -days * 86400)
            first = self._conn.execute("SELECT MIN(seq) AS s FROM flow_ledger").fetchone()["s"]
            if first is None:
                return 0
            # only the unbroken run of expired rows at the start: a newer row is never dropped, whatever its seq
            keep = self._conn.execute("SELECT MIN(seq) AS s FROM flow_ledger WHERE ts >= ?", (cutoff,)).fetchone()["s"]
            last = (keep - 1) if keep is not None else self._conn.execute("SELECT MAX(seq) AS s FROM flow_ledger").fetchone()["s"]
            if last < first:
                return 0
            row = self._conn.execute("SELECT seq,hash,ts FROM flow_ledger WHERE seq=?", (last,)).fetchone()
            n = last - first + 1
            note = {**{f: None for f in FIELDS}, "ts": now_iso(), "kind": "audit.prune", "src": "hub", "src_kind": "hub",
                    "dst": "hub", "dst_host": "", "via": "internal", "cred": "", "remote": "", "verified": 1, "recipe": "",
                    "step": "", "outcome": "ok",
                    "detail": dumps({"rows": n, "through_seq": row["seq"], "through_hash": row["hash"], "older_than_days": days})}
            head = self._db_head()
            self._conn.execute("BEGIN IMMEDIATE")   # the row that says so, the anchor and the removal: all or nothing
            try:
                head = self._insert(head, note)
                for k, v in (("anchor", dumps({"seq": row["seq"], "hash": row["hash"], "ts": row["ts"], "at": now_iso()})),
                             ("pruned_through", str(row["seq"]))):
                    self._conn.execute("INSERT INTO flow_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
                self._conn.execute("DELETE FROM flow_ledger WHERE seq <= ?", (row["seq"],))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._head = head
            return n

    def close(self) -> None:
        atexit.unregister(self.shutdown)
        self.shutdown()     # read counters and refusal counts still in memory
        if self._q is not None and self._writer is not None and self._writer.is_alive():
            self._q.put(None)
            self._writer.join(timeout=10)
        self._q = None
        with self._lock:
            self._conn.close()
        with self._rlock:
            self._rconn.close()


def verify_file(path: str | Path, witness: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Verify a ledger file without a running hub (read-only)."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")       # one snapshot for the anchor and the rows (a prune may commit meanwhile)
        a = conn.execute("SELECT value FROM flow_meta WHERE key='anchor'").fetchone()
        anchor = loads(a["value"], None) if a else None
        prev, expect = (anchor["hash"], anchor["seq"] + 1) if anchor else (GENESIS, 1)
        out: dict[str, Any] = {"ok": True, "rows": 0, "first_seq": None, "last_seq": anchor["seq"] if anchor else 0,
                               "head_hash": prev, "broken_at": None, "reason": "", "checked_at": now_iso(),
                               "anchor_seq": anchor["seq"] if anchor else None}
        want = {int(w["seq"]): str(w["hash"]) for w in (witness or []) if isinstance(w, dict) and "seq" in w and "hash" in w}
        seen: dict[int, str] = {}
        cur = conn.execute(f"SELECT {','.join(FIELDS)},prev_hash,hash FROM flow_ledger ORDER BY seq")
        for r in cur:
            row = dict(r)
            why = ""
            if row["seq"] != expect:
                why = f"seq {expect} is missing (found {row['seq']})" if row["seq"] > expect else f"seq {row['seq']} is out of order"
            elif row["prev_hash"] != prev:
                why = "the link to the previous row does not match (a row was removed, added or moved)"
            elif row_hash(prev, row) != row["hash"]:
                why = "the row does not match its hash (it was changed)"
            if why:
                out.update(ok=False, broken_at=row["seq"], reason=why)
                break
            if out["first_seq"] is None:
                out["first_seq"] = row["seq"]
            if row["seq"] in want:
                seen[row["seq"]] = row["hash"]
            prev, expect = row["hash"], row["seq"] + 1
            out["rows"] += 1
            out["last_seq"], out["head_hash"] = row["seq"], row["hash"]
        if want:
            bad = []
            for seq, h in sorted(want.items()):
                if anchor and seq < anchor["seq"]:
                    continue                    # dropped by retention; nothing left to compare
                got = anchor["hash"] if anchor and seq == anchor["seq"] else seen.get(seq)
                if seq == 0 and h == GENESIS:
                    continue
                if got != h:
                    bad.append(seq)
            out["witness"] = {"checked": len(want), "mismatch": bad}
            if bad and out["ok"]:
                out.update(ok=False, broken_at=bad[0],
                           reason="a head saved elsewhere does not match (the chain was rebuilt or its end was cut off)")
        return out
    finally:
        conn.close()
