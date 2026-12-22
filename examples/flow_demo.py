#!/usr/bin/env python3
"""Start a throw-away hub filled with made-up flow data, to look at /flow and /settings.

    PYTHONPATH=. python3 examples/flow_demo.py [port]      # then open http://127.0.0.1:8799/flow

Everything is invented (agent names, sizes, callers); nothing is read from a real hub.
"""
import random
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from agent_hub.server import Hub, make_server
from agent_hub.store import Store

AGENTS = [("claude-a", "claude", "box-1", {}), ("claude-b", "claude", "box-2", {}),
          ("codex-a", "codex", "box-1", {"sandbox": "workspace-write"}), ("kimi-a", "kimi", "box-3", {}),
          ("grok-build", "grok", "box-2", {"sandbox": "strict", "allow_remotes": ["example\\.com[:/]demo/"]}),
          ("api-a", "api", "box-3", {})]
CALLERS = [("web-ui", "human-ui", 5), ("nightly-job", "client", 3), ("schedule:sch_demo", "scheduler", 2),
           ("mcp:mcp-token", "mcp-client", 2), ("unknown", "unknown", 1)]


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def fill(hub, days=30, seed=7):
    rnd, led, now = random.Random(seed), hub.ledger, time.time()
    for name, kind, host, meta in AGENTS:
        hub.store.heartbeat(name, kind, host, meta=meta)
    events = []
    n = 0

    def call(t, src, skind, dst, req, res, outcome="ok", depth=0, recipe="single", step="run"):
        nonlocal n
        n += 1
        rid, tid = f"run_{n:012x}", f"task_{n:012x}"
        host = next(a[2] for a in AGENTS if a[0] == dst)
        events.append((t, "run.start", dict(src=src, src_kind=skind, dst="hub", run_id=rid, recipe=recipe, outcome="started",
                                            req=(req, None), detail={"depth": depth, "agents": [dst]})))
        events.append((t + 0.1, "task.create", dict(src=src, src_kind=skind, dst=dst, dst_host=host, run_id=rid, task_id=tid,
                                                    recipe=recipe, step=step, outcome="queued", req=(req, "0" * 64))))
        dur = rnd.randint(4000, 240000)
        events.append((t + dur / 1000, "task.finish", dict(
            src=src, src_kind=skind, dst=dst, dst_host=host, run_id=rid, task_id=tid, recipe=recipe, step=step, outcome=outcome,
            res=(res if outcome == "ok" else 120, "0" * 64), req_tokens=req // 3 + rnd.randint(2000, 40000),
            res_tokens=res // 4, cost_usd=round(rnd.random() * 0.4, 3) if dst.startswith(("claude", "api")) else None,
            duration_ms=dur, detail={"exit_code": 0 if outcome == "ok" else 1})))

    for _ in range(days * 22):
        t = now - rnd.random() * days * 86400
        hour = time.localtime(t).tm_hour
        if 1 <= hour < 7 and rnd.random() < 0.8:
            continue                                    # people sleep
        src, skind, _ = rnd.choices(CALLERS, weights=[c[2] for c in CALLERS])[0]
        dst = rnd.choices(AGENTS, weights=[6, 4, 5, 2, 2, 1])[0][0]
        out = rnd.choices(["ok", "failed", "refused", "cancelled"], weights=[90, 6, 2, 2])[0]
        call(t, src, skind, dst, rnd.randint(800, 30000), rnd.randint(500, 16000), out)
    for i in range(24):                                 # a burst: one caller hammering one agent
        call(now - 5 * 3600 + i * 9, "nightly-job", "client", "kimi-a", 2500, 1800)
    call(now - 3 * 3600, "web-ui", "human-ui", "claude-a", 1_400_000, 900_000)           # far bigger than usual
    call(now - 2 * 3600, "claude-a", "agent", "codex-a", 9000, 4000, depth=1)            # agent -> agent
    call(now - 2 * 3600 + 60, "codex-a", "agent", "claude-b", 7000, 3000, depth=2)       # ... -> agent again
    events.append((now - 4000, "auth.denied", dict(src="unknown", src_kind="unknown", dst="hub", outcome="refused",
                                                   detail={"status": 401, "method": "POST", "route": "/mcp", "count": 31})))
    for i in range(30):
        events.append((now - i * 3600 - 50, "mcp.call", dict(src="mcp:mcp-token", src_kind="mcp-client", dst="hub", outcome="ok",
                                                             req=(rnd.randint(80, 900), None), res=(rnd.randint(400, 9000), None),
                                                             duration_ms=rnd.randint(20, 900), detail={"method": "tools/call", "tool": "get_run"})))
        events.append((now - i * 3600 - 10, "read.summary", dict(src="web-ui", src_kind="human-ui", dst="hub", outcome="ok",
                                                                 res=(rnd.randint(20000, 400000), None), detail={"requests": rnd.randint(20, 300)})))
    for t, kind, kw in sorted(events, key=lambda e: e[0]):
        if t <= now:
            led.append(kind, ts=iso(t), via="demo", **kw)
    led.verify()


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8799
    tmp = tempfile.mkdtemp(prefix="hub-flow-demo-")
    hub = Hub(Store(Path(tmp) / "hub.sqlite3"), token=None, read_token=None, reaper=False, scheduler=False)
    fill(hub)
    srv = make_server("127.0.0.1", port, hub)
    print(f"demo hub with made-up data: http://127.0.0.1:{srv.server_address[1]}/flow   (data: {tmp})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
