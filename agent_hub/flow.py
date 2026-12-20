"""Reading the flow ledger: who -> whom totals, time series, the entry list, flags, and backfill.

Nothing here writes to the chained table. Flags are computed when asked (never stored), so changing a
threshold re-judges the past too, and nothing here stops or refuses a call.
"""
from __future__ import annotations

import math
import sqlite3
import statistics
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import audit
from .util import dumps, loads, now_iso

PERIODS = {"1h": (3600, 300), "24h": (86400, 3600), "7d": (7 * 86400, 6 * 3600), "30d": (30 * 86400, 86400)}
BASELINE_SEC = 30 * 86400
BAD_OUTCOMES = ("failed", "refused", "cancelled", "alarm")
FLAGS = ("chain", "burst", "size", "night")
_COLS = ",".join(audit.FIELDS)
MAX_ROWS = 200_000


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _epoch(iso: str) -> float:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


_WINDOW_LOCK = threading.Lock()


def load_rows(ledger: audit.Ledger, since: str, until: str | None = None) -> list[dict[str, Any]]:
    """Live rows and backfilled rows from `since`, oldest first. Backfilled rows are marked origin='backfill'."""
    conn = ledger.reader()
    try:
        out: list[dict[str, Any]] = []
        for table, origin, extra in (("flow_ledger", "live", ",hash"), ("flow_backfill", "backfill", ",'' AS hash")):
            q = f"SELECT {_COLS}{extra} FROM {table} WHERE ts >= ?"
            args: list[Any] = [since]
            if until:
                q += " AND ts < ?"
                args.append(until)
            for r in conn.execute(q + " ORDER BY seq DESC LIMIT ?", args + [MAX_ROWS]):
                row = dict(r)
                if origin == "backfill" and conn.execute(
                        "SELECT 1 FROM flow_ledger WHERE kind=? AND " + ("task_id=?" if row["task_id"] else "run_id=?") + " LIMIT 1",
                        (row["kind"], row["task_id"] or row["run_id"])).fetchone():
                    continue    # the live ledger has this event too (it happened while the backfill ran): count it once
                row["detail"] = loads(row["detail"], {}) or {}
                row["origin"] = origin
                row["id"] = ("L" if origin == "live" else "B") + str(abs(row["seq"]))
                out.append(row)
        out.sort(key=lambda r: (r["ts"], r["seq"]))
        return out
    finally:
        conn.close()


# ---------------------------------------------------------------------------------------------------
# flags
# ---------------------------------------------------------------------------------------------------
def _weight(r: dict[str, Any]) -> int:
    c = r["detail"].get("count")
    return int(c) if isinstance(c, int) and c > 0 else 1


def _is_call(r: dict[str, Any]) -> bool:
    k = r["kind"]
    # run.start is left out on purpose: its tasks (task.create) or the MCP call that started it already count
    return k in ("task.create", "auth.denied", "api.rejected") or \
        (k == "mcp.call" and r["detail"].get("method") == "tools/call")


def _sizes(r: dict[str, Any]) -> list[tuple[str, int]]:
    """(baseline key, bytes) pairs worth judging on this row."""
    k, out = r["kind"], []
    if k in ("task.create", "run.start", "mcp.call", "message.post", "artifact.add") and r["req_bytes"]:
        out.append((f"{k}>{r['dst']}", r["req_bytes"]))
    if k in ("task.finish", "mcp.call", "run.finish") and r["res_bytes"]:
        out.append((f"{k}<{r['dst']}", r["res_bytes"]))
    return out


def compute_flags(rows: list[dict[str, Any]], s: dict[str, Any]) -> None:
    """Set row['flags'] on every row (rows: oldest first, ideally covering the 30-day baseline)."""
    for r in rows:
        r["flags"] = []
    # 1. chain depth: an agent's call that itself came out of an agent's task
    for r in rows:
        if r["kind"] == "run.start" and int(r["detail"].get("depth") or 0) >= s["flag_chain_depth"]:
            r["flags"].append("chain")
    # 2. burst: many calls from one caller to one receiver in a short time
    win, need = s["flag_burst_window_sec"], s["flag_burst_count"]
    pairs: dict[tuple[str, str], list[tuple[float, int, dict]]] = {}
    for r in rows:
        if _is_call(r):
            pairs.setdefault((r["src"], r["dst"]), []).append((_epoch(r["ts"]), _weight(r), r))
    for items in pairs.values():
        lo, total = 0, 0
        marked_to = -1
        for hi, (t, w, _) in enumerate(items):
            total += w
            while t - items[lo][0] > win:
                total -= items[lo][1]
                lo += 1
            if total >= need:
                for i in range(max(lo, marked_to + 1), hi + 1):
                    items[i][2]["flags"].append("burst")
                marked_to = hi
    # 3. size: far bigger than usual for that receiver (or simply huge)
    base: dict[str, list[int]] = {}
    for r in rows:
        for key, b in _sizes(r):
            base.setdefault(key, []).append(b)
    med = {k: statistics.median(v) for k, v in base.items() if len(v) >= 5}
    for r in rows:
        for key, b in _sizes(r):
            m = med.get(key)
            if b >= s["flag_size_abs_bytes"] or (m and b >= s["flag_size_min_bytes"] and b >= s["flag_size_factor"] * m):
                r["flags"].append("size")
                r["detail"] = {**r["detail"], "usual_bytes": int(m) if m else None}
                break
    # 4. night: a call that did not come from the human UI or the scheduler, in the small hours (hub local time)
    a, b = s["flag_night_start"], s["flag_night_end"]
    for r in rows:
        if r["kind"] == "run.start" or (r["kind"] == "task.create" and not r["run_id"]) or \
                (r["kind"] == "mcp.call" and r["detail"].get("method") == "tools/call"):
            if r["src_kind"] in ("human-ui", "scheduler", "hub"):
                continue
            h = time.localtime(_epoch(r["ts"])).tm_hour
            if (a <= h < b) if a <= b else (h >= a or h < b):
                r["flags"].append("night")


def flagged_window(ledger: audit.Ledger, period: str) -> tuple[list[dict[str, Any]], float, float, int, bool]:
    """Rows of the period with flags set (judged against the 30-day baseline).
    -> (rows, from, to, bucket, truncated). The loaded window is kept for a few seconds while the ledger does
    not change, so the summary and the entry list of one page refresh (and several viewers) share one pass."""
    span, bucket = PERIODS.get(period, PERIODS["24h"])
    settings = ledger.settings()
    conn = ledger.reader()
    try:
        mark = (conn.execute("SELECT MAX(seq) FROM flow_ledger").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM flow_backfill").fetchone()[0], dumps(settings))
    finally:
        conn.close()
    with _WINDOW_LOCK:      # one rebuild at a time: viewers arriving together wait for it and share the result
        now = time.time()
        cached = getattr(ledger, "_flow_window", None)
        if cached and cached[0] == mark and now - cached[1] < 10:
            rows, now, truncated = cached[2], cached[1], cached[3]
        else:
            rows = load_rows(ledger, _iso(now - BASELINE_SEC), _iso(now + 1))
            compute_flags(rows, settings)
            live = sum(1 for r in rows if r["origin"] == "live")
            truncated = live >= MAX_ROWS or len(rows) - live >= MAX_ROWS
            ledger._flow_window = (mark, now, rows, truncated)
    start = _iso(now - span)
    # the row dicts are shared with the cache and with other requests: nothing below may change them
    return [r for r in rows if r["ts"] >= start], now - span, now, bucket, truncated


# ---------------------------------------------------------------------------------------------------
# summary (graph + matrix + series)
# ---------------------------------------------------------------------------------------------------
def _edge() -> dict[str, Any]:
    return {"calls": 0, "req_bytes": 0, "res_bytes": 0, "req_tokens": 0, "res_tokens": 0, "cost_usd": 0.0,
            "failed": 0, "refused": 0, "cancelled": 0, "reads": 0, "flagged": 0}


def summary(ledger: audit.Ledger, period: str = "24h") -> dict[str, Any]:
    period = period if period in PERIODS else "24h"
    rows, t0, t1, bucket, truncated = flagged_window(ledger, period)
    edges: dict[tuple[str, str], dict[str, Any]] = {}
    nodes: dict[str, dict[str, Any]] = {}
    relays: dict[tuple[str, str], int] = {}
    nb = math.ceil((t1 - t0) / bucket)
    series: dict[str, dict[str, dict[str, list[int]]]] = {"by_agent": {}, "by_kind": {}}
    flags = {f: 0 for f in FLAGS}
    totals = {"events": len(rows), "runs": 0, **_edge(), "backfilled": 0, "unknown_caller": 0}

    def node(name: str, kind: str = "", host: str = "") -> dict[str, Any]:
        n = nodes.setdefault(name, {"id": name, "kind": "", "host": "", "out_bytes": 0, "in_bytes": 0, "calls": 0})
        n["kind"], n["host"] = n["kind"] or kind, n["host"] or host
        return n

    def edge(r: dict[str, Any]) -> dict[str, Any]:
        e = edges.setdefault((r["src"], r["dst"]), {"src": r["src"], "dst": r["dst"], "src_kind": r["src_kind"], **_edge()})
        node(r["src"], r["src_kind"])
        node(r["dst"], "hub" if r["dst"] == "hub" else "agent", r["dst_host"])
        return e

    def add_series(group: str, key: str, r: dict[str, Any], nbytes: int, calls: int) -> None:
        i = min(nb - 1, max(0, int((_epoch(r["ts"]) - t0) // bucket)))
        s = series[group].setdefault(key, {"bytes": [0] * nb, "calls": [0] * nb})
        s["bytes"][i] += nbytes
        s["calls"][i] += calls

    for r in rows:
        k, w = r["kind"], _weight(r)
        rq, rs = int(r["req_bytes"] or 0), int(r["res_bytes"] or 0)
        for f in r["flags"]:
            flags[f] += 1
        if r["origin"] == "backfill":
            totals["backfilled"] += 1
        if k == "run.start":
            totals["runs"] += 1
            if r["src_kind"] == "unknown":
                totals["unknown_caller"] += 1
        e = None
        if k == "task.create":
            e = edge(r)
            e["calls"] += 1
            e["req_bytes"] += rq
            add_series("by_agent", r["dst"], r, rq, 1)
            add_series("by_kind", "request", r, rq, 1)
            for up in r["detail"].get("upstream") or []:
                relays[(up, r["dst"])] = relays.get((up, r["dst"]), 0) + 1
        elif k == "task.finish":
            e = edge(r)
            e["res_bytes"] += rs
            e["req_tokens"] += int(r["req_tokens"] or 0)
            e["res_tokens"] += int(r["res_tokens"] or 0)
            e["cost_usd"] += float(r["cost_usd"] or 0)
            if r["outcome"] in ("failed", "refused", "cancelled"):
                e[r["outcome"]] += 1
            add_series("by_agent", r["dst"], r, rs, 0)
            add_series("by_kind", "result", r, rs, 0)
        elif k == "mcp.call":
            e = edge(r)
            e["calls"] += 1
            e["req_bytes"] += rq
            e["res_bytes"] += rs
            e["failed"] += 1 if r["outcome"] == "failed" else 0
            add_series("by_agent", "hub", r, rq + rs, 1)
            add_series("by_kind", "mcp", r, rq + rs, 1)
        elif k in ("message.post", "artifact.add", "api.write"):    # api.write: caller -> hub, ignored ones too
            e = edge(r)
            e["calls"] += 1
            e["req_bytes"] += rq
            add_series("by_agent", r["dst"], r, rq, 1)
            add_series("by_kind", "other", r, rq, 1)
        elif k == "read.summary":
            e = edge(r)
            e["res_bytes"] += rs
            e["reads"] += int(r["detail"].get("requests") or 0)
            add_series("by_agent", "hub", r, rs, 0)
            add_series("by_kind", "read", r, rs, 0)
        elif k in ("auth.denied", "api.rejected"):
            e = edge(r)
            e["refused"] += w
        if e is not None and r["flags"]:
            e["flagged"] += 1
    for e in edges.values():
        e["cost_usd"] = round(e["cost_usd"], 6)
        for f in ("calls", "req_bytes", "res_bytes", "req_tokens", "res_tokens", "failed", "refused", "cancelled", "reads", "flagged"):
            totals[f] += e[f]
        totals["cost_usd"] += e["cost_usd"]
        nodes[e["src"]]["out_bytes"] += e["req_bytes"]
        nodes[e["src"]]["in_bytes"] += e["res_bytes"]
        nodes[e["src"]]["calls"] += e["calls"]
        if e["dst"] != e["src"]:        # a call to oneself is one call, not two
            nodes[e["dst"]]["in_bytes"] += e["req_bytes"]
            nodes[e["dst"]]["out_bytes"] += e["res_bytes"]
            nodes[e["dst"]]["calls"] += e["calls"]
    totals["cost_usd"] = round(totals["cost_usd"], 6)
    totals["flagged"] = sum(1 for r in rows if r["flags"])

    def top(group: dict[str, dict[str, list[int]]], keep: int = 7) -> dict[str, Any]:
        order = sorted(group, key=lambda k: -sum(group[k]["bytes"]))
        keys = order[:keep]
        out = {k: group[k] for k in keys}
        if len(order) > keep:
            other = {"bytes": [0] * nb, "calls": [0] * nb}
            for k in order[keep:]:
                for f in ("bytes", "calls"):
                    other[f] = [a + b for a, b in zip(other[f], group[k][f])]
            out["(other)"] = other
            keys = keys + ["(other)"]
        return {"keys": keys, "data": out}

    return {
        "period": period, "from": _iso(t0), "to": _iso(t1), "recording": ledger.settings()["recording"],
        "truncated": truncated,     # true = more rows in 30 days than one pass loads; the numbers are then a lower bound
        "totals": totals, "flags": flags,
        "nodes": sorted(nodes.values(), key=lambda n: -(n["out_bytes"] + n["in_bytes"])),
        "edges": sorted(edges.values(), key=lambda e: -(e["req_bytes"] + e["res_bytes"])),
        "relays": [{"src": a, "dst": b, "calls": n} for (a, b), n in sorted(relays.items(), key=lambda kv: -kv[1])],
        "series": {"bucket_sec": bucket, "start": [_iso(t0 + i * bucket) for i in range(nb)],
                   "by_agent": top(series["by_agent"]), "by_kind": top(series["by_kind"])},
        "chain": {"head": ledger.head(), "last_verify": ledger.last_verify(), "write_errors": ledger.errors,
                  "alarms": ledger.alarms},
    }


def entries(ledger: audit.Ledger, period: str = "24h", *, src: str = "", dst: str = "", kind: str = "",
            failed: bool = False, flagged: bool = False, limit: int = 100, offset: int = 0) -> dict[str, Any]:
    period = period if period in PERIODS else "24h"
    rows, _, _, _, truncated = flagged_window(ledger, period)
    rows.reverse()
    out = [r for r in rows
           if (not src or r["src"] == src) and (not dst or r["dst"] == dst)
           and (not kind or r["kind"] == kind or r["kind"].startswith(kind + "."))
           and (not failed or r["outcome"] in BAD_OUTCOMES) and (not flagged or r["flags"])]
    limit, offset = max(1, min(int(limit), 500)), max(0, int(offset))
    page = out[offset:offset + limit]
    return {"period": period, "total": len(out), "offset": offset, "limit": limit, "entries": page, "truncated": truncated,
            "kinds": sorted({r["kind"] for r in rows}), "srcs": sorted({r["src"] for r in rows}),
            "dsts": sorted({r["dst"] for r in rows})}


# ---------------------------------------------------------------------------------------------------
# permissions (read-only view for the settings page)
# ---------------------------------------------------------------------------------------------------
def permissions(hub: Any) -> dict[str, Any]:
    """What each key may do and how each agent is fenced in, as far as the hub knows. Never a key's value."""
    oauth = getattr(hub, "oauth", None)
    keys = [
        {"name": "HUB_TOKEN", "set": bool(hub.token), "reach": "全部（読む・書く・/mcp）",
         "shared_by": "ランナー・hubctl・hub-mcp（stdio）・Web UI で共用"},
        {"name": "HUB_READ_TOKEN", "set": bool(hub.read_token), "reach": "読むだけ（GET）", "shared_by": "見るだけのブラウザー"},
        {"name": "HUB_MCP_TOKEN", "set": bool(getattr(hub, "mcp_token", None)), "reach": "POST /mcp だけ",
         "shared_by": "遠くの MCP の客すべてで共用"},
        {"name": "HUB_ADMIN_TOKEN", "set": bool(hub.admin_token), "reach": "記録と印の設定を変える時（HUB_TOKEN に加えて）",
         "shared_by": "オーナーだけ"},
        {"name": "OAuth (/mcp)", "set": oauth is not None, "reach": "POST /mcp だけ", "shared_by": "客ごとに 1 つ"},
    ]
    agents = []
    for a in hub.store.list_agents():
        m = a.get("meta") or {}
        # a runner only reports the fences set in its runner.json; an older runner reports none of them,
        # so "nothing reported" means "the adapter's default, or a runner that does not report yet"
        agents.append({
            "name": a["name"], "kind": a["kind"], "host": a["host"], "online": a["online"],
            "reported": any(k in m for k in ("sandbox", "bypass_sandbox", "permission_mode", "allow_remotes")),
            "sandbox": str(m["sandbox"])[:40] if m.get("sandbox") else None, "bypass_sandbox": bool(m.get("bypass_sandbox")),
            "permission_mode": str(m["permission_mode"])[:40] if m.get("permission_mode") else None,
            "allow_remotes": [str(x)[:120] for x in (m.get("allow_remotes") or [])][:20],
        })
    return {"open": hub.token is None, "keys": keys, "agents": agents,
            "per_agent_allow_list": False}   # the hub has none: whoever holds HUB_TOKEN can send a task to any agent


# ---------------------------------------------------------------------------------------------------
# backfill
# ---------------------------------------------------------------------------------------------------
def backfill(audit_db: str | Path, hub_db: str | Path) -> dict[str, int]:
    """Rebuild the flow_backfill table from the runs / tasks the hub DB still holds, for everything the live
    ledger did not see. These rows are outside the chain (they were made afterwards and prove nothing);
    callers are whatever `created_by` said. Safe to run again: the table is rebuilt each time."""
    src = sqlite3.connect(f"file:{hub_db}?mode=ro", uri=True, timeout=10)
    src.row_factory = sqlite3.Row
    dst = sqlite3.connect(str(audit_db), timeout=30, isolation_level=None)
    dst.row_factory = sqlite3.Row
    try:
        dst.executescript(audit.SCHEMA)
        # what the live ledger already holds, per event: a task made before the ledger existed but finished after
        # it has a live finish and only its creation is rebuilt (nothing is counted twice, nothing is left out)
        def live_events() -> set[tuple[str, str]]:
            return {(r[0], r[1]) for r in dst.execute(
                "SELECT DISTINCT kind, COALESCE(task_id, run_id) FROM flow_ledger "
                "WHERE kind IN ('run.start','run.finish','task.create','task.finish')")}

        live = live_events()
        live_runs = {i for k, i in live if k == "run.start"}
        live_tasks = {i for k, i in live if k == "task.create"}
        agents = {r["name"]: r["host"] for r in src.execute("SELECT name,host FROM agents")}
        rows: list[dict[str, Any]] = []

        def add(ts: str, kind: str, **kw: Any) -> None:
            if (kind, kw.get("task_id") or kw.get("run_id")) in live:
                return
            rb, rsha = audit.measure(kw.pop("req", None))
            sb, ssha = audit.measure(kw.pop("res", None))
            detail = {k: v for k, v in (kw.pop("detail", None) or {}).items() if v not in (None, "", [], {})}
            rows.append({**{f: None for f in audit.FIELDS}, "ts": ts, "kind": kind, "src": "", "src_kind": "", "dst": "",
                         "dst_host": "", "via": "backfill", "cred": "", "remote": "", "verified": 0, "recipe": "", "step": "",
                         "outcome": "", "req_bytes": rb, "req_sha256": rsha, "res_bytes": sb, "res_sha256": ssha,
                         "detail": dumps({**detail, "backfilled": True}), **kw})

        origin: dict[str, tuple[str, str, str]] = {}
        for r in src.execute("SELECT * FROM runs ORDER BY created_at"):
            name, kind, _ = audit.classify_name(r["created_by"], agents)
            origin[r["id"]] = (name, kind, r["recipe"])
            spec = loads(r["spec"], {}) or {}
            base = dict(src=name, src_kind=kind, dst="hub", run_id=r["id"], recipe=r["recipe"])
            parts = spec.get("solvers") or spec.get("members") or spec.get("agents") or ([spec["agent"]] if spec.get("agent") else [])
            add(r["created_at"], "run.start", **base, outcome="started",
                req=spec.get("prompt") if isinstance(spec.get("prompt"), str) else None,
                detail={"depth": 1 if kind == "agent" else 0, "declared": audit.clean(r["created_by"]),
                        "agents": [audit.clean(a) for a in parts if isinstance(a, str)][:32],
                        "followup_of": audit.clean(spec.get("parent_run"), 40) if isinstance(spec.get("parent_run"), str) else None})
            if r["status"] in ("done", "failed", "cancelled"):
                add(r["updated_at"], "run.finish", **base, outcome={"done": "ok"}.get(r["status"], r["status"]),
                    res=r["summary"] or None, duration_ms=audit._ms_between(r["created_at"], r["updated_at"]))
        for t in src.execute("SELECT * FROM tasks ORDER BY created_at"):
            name, kind, recipe = origin.get(t["run_id"] or "", ("unknown", "unknown", ""))
            meta = loads(t["meta"], {}) or {}
            base = dict(src=name, src_kind=kind, dst=audit.clean(t["agent"], 80), run_id=t["run_id"], task_id=t["id"],
                        recipe=recipe, step=t["step"] or "")
            add(t["created_at"], "task.create", **base, dst_host=audit.clean(agents.get(t["agent"])), outcome="queued",
                req=t["prompt"], detail={"model": audit.clean(meta.get("model"), 48)})
            if t["status"] in ("done", "failed", "cancelled"):
                tin, tout, cost = audit.usage_numbers(meta.get("usage"))
                err = t["error"] or ""
                refused = "allow_remotes" if "allow_remotes" in err else ""
                dur = int(float(meta["duration_s"]) * 1000) if isinstance(meta.get("duration_s"), (int, float)) else \
                    audit._ms_between(t["started_at"], t["finished_at"])
                add(t["finished_at"] or t["updated_at"], "task.finish", **base,
                    dst_host=audit.clean(meta.get("host")) or audit.clean(agents.get(t["agent"])),
                    outcome="ok" if t["status"] == "done" else ("refused" if refused else t["status"]),
                    res=t["result"] if t["result"] is not None else (err or None),
                    req_tokens=tin, res_tokens=tout, cost_usd=cost, duration_ms=dur,
                    detail={"exit_code": meta.get("exit_code"), "agent_kind": audit.clean(meta.get("kind"), 24), "refused": refused})
        rows.sort(key=lambda r: r["ts"])
        dst.execute("BEGIN IMMEDIATE")
        try:
            dst.execute("DELETE FROM flow_backfill")
            now_live = live_events()    # again, inside the transaction: the hub may have recorded more meanwhile
            rows = [r for r in rows if (r["kind"], r.get("task_id") or r.get("run_id")) not in now_live]
            n = len(rows)
            dst.executemany(f"INSERT INTO flow_backfill({_COLS}) VALUES({','.join('?' * len(audit.FIELDS))})",
                            [[-(n - i) if f == "seq" else r.get(f) for f in audit.FIELDS] for i, r in enumerate(rows)])
            dst.execute("INSERT INTO flow_meta(key,value) VALUES('backfill',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (dumps({"at": now_iso(), "rows": n}),))
            dst.execute("COMMIT")
        except Exception:
            dst.execute("ROLLBACK")
            raise
        return {"rows": len(rows), "runs": sum(1 for r in rows if r["kind"] == "run.start"),
                "tasks": sum(1 for r in rows if r["kind"] == "task.create"),
                "skipped_live_runs": len(live_runs), "skipped_live_tasks": len(live_tasks)}
    finally:
        src.close()
        dst.close()


# ---------------------------------------------------------------------------------------------------
# command line: works on the files directly, with or without a running hub
# ---------------------------------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    import os
    import sys

    from .util import load_dotenv

    load_dotenv()
    ap = argparse.ArgumentParser(prog="hub-audit", description="agent-hub flow ledger: verify / head / backfill (reads the files directly)")
    ap.add_argument("--data-dir", help="hub data dir (default $HUB_DATA_DIR or ~/.agent-hub)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("verify", help="walk the hash chain; exit 1 if it is broken")
    p.add_argument("--witness", help="file of heads saved earlier on another machine (one JSON {seq,hash} per line)")
    sub.add_parser("head", help="print the current head {seq, hash} as one JSON line (append it to a file on another machine)")
    sub.add_parser("backfill", help="rebuild the 'made afterwards' rows from the runs / tasks still in the hub DB")
    a = ap.parse_args(argv)
    data = Path(a.data_dir or os.environ.get("HUB_DATA_DIR") or Path.home() / ".agent-hub").expanduser()
    db = data / "audit.sqlite3"
    if a.cmd == "backfill":
        print(json.dumps(backfill(db, data / "hub.sqlite3"), ensure_ascii=False))
        return 0
    if not db.is_file():
        print(f"no ledger at {db}", file=sys.stderr)
        return 2
    if a.cmd == "head":
        res = audit.verify_file(db)
        print(json.dumps({"seq": res["last_seq"], "hash": res["head_hash"], "rows": res["rows"], "at": now_iso(), "ok": res["ok"]}))
        return 0 if res["ok"] else 1
    witness = None
    if a.witness:
        witness = []
        for line in Path(a.witness).read_text(encoding="utf-8").splitlines():
            try:
                witness.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    res = audit.verify_file(db, witness)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    if res["ok"]:
        print(f"OK: {res['rows']} rows, the chain is unbroken (head seq {res['last_seq']})", file=sys.stderr)
    else:
        print(f"BROKEN at seq {res['broken_at']}: {res['reason']}", file=sys.stderr)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
