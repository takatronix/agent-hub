#!/usr/bin/env python3
"""How much the flow ledger costs the hub. Not a unit test (run by hand):

    PYTHONPATH=. python3 tests/bench_audit.py

Measures, with made-up data: one ledger row (alone and from 50 threads), a hub write request and a hub read
request with recording on vs off under 50 simultaneous clients, and a full chain verification.
"""
import json
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agent_hub.audit import Ledger
from agent_hub.server import Hub, make_server
from agent_hub.store import Store


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))]


def show(name, xs):
    print(f"{name:<46} n={len(xs):<6} mean {statistics.mean(xs) * 1000:7.3f} ms   p50 {pct(xs, .5) * 1000:7.3f}   "
          f"p99 {pct(xs, .99) * 1000:7.3f}   max {max(xs) * 1000:7.3f}")


CLIENT = r"""
import json, sys, time
from concurrent.futures import ThreadPoolExecutor
from agent_hub.client import HubClient
url, body, resets = sys.argv[1], "x" * 12000, [0]
def call(fn):
    # the stock ThreadingHTTPServer keeps a listen queue of 5: a burst of 50 new connections gets some reset,
    # ledger or not. Retry those and count them.
    while True:
        t = time.perf_counter()
        try:
            fn(); return time.perf_counter() - t
        except Exception:
            resets[0] += 1; time.sleep(0.01)
def write(_):
    c = HubClient(url, "w", headers={"X-Hub-Client": "bench"})
    return call(lambda: c.post("/api/tasks", {"prompt": body, "agent": "agent-a"}))
def read(_):
    c = HubClient(url, "w", headers={"X-Hub-Client": "bench"})
    return call(lambda: c.get("/api/agents"))
out = []
for name, fn, workers, n in (("POST /api/tasks  1 at a time", write, 1, 300), ("GET  /api/agents 1 at a time", read, 1, 300),
                             ("POST /api/tasks 50 at once  ", write, 50, 2000), ("GET  /api/agents 50 at once  ", read, 50, 2000)):
    t0 = time.perf_counter()
    with ThreadPoolExecutor(workers) as ex:
        xs = sorted(ex.map(fn, range(n)))
    wall = time.perf_counter() - t0
    out.append(f"{name}  p50 {xs[n // 2] * 1000:7.2f} ms  p90 {xs[int(n * .9)] * 1000:7.2f}  p99 {xs[int(n * .99)] * 1000:8.2f}  {n / wall:7.0f} req/s  resets {resets[0]}")
print(json.dumps(out))
"""
def timed(fn):
    t = time.perf_counter()
    fn()
    return time.perf_counter() - t


def main():
    body = "x" * 12000          # about the average prompt size
    with tempfile.TemporaryDirectory() as tmp:
        led = Ledger(Path(tmp) / "a.sqlite3")
        show("ledger row, 1 thread (12 KB body hashed)", [timed(lambda: led.append("task.create", src="c", src_kind="client", dst="a", req=body)) for _ in range(5000)])
        with ThreadPoolExecutor(50) as ex:
            show("ledger row, 50 threads, no writer thread", list(ex.map(lambda _: timed(lambda: led.append("task.create", src="c", src_kind="client", dst="a", req=body)), range(5000))))
        for _ in range(90000):
            led.append("task.create", src="c", src_kind="client", dst="a", req=(100, None))
        res = led.verify()
        print(f"{'verify the whole chain':<46} rows={res['rows']}  {res['ms']} ms  ok={res['ok']}")
        led.close()

    # The hub under load, clients in another process (as in real life; in-process clients would fight the
    # hub for the GIL and distort the picture). Alternate OFF / ON a few times: one machine's runs vary a lot.
    for recording in (False, True, False, True):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub(Store(Path(tmp) / "hub.sqlite3"), token="w", read_token=None, reaper=False, scheduler=False)
            hub.ledger.set_settings({"recording": recording})
            srv = make_server("127.0.0.1", 0, hub)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            hub.store.heartbeat("agent-a", "fake", "box")
            out = subprocess.run([sys.executable, "-c", CLIENT, url], capture_output=True, text=True, check=True).stdout
            rows = hub.ledger.head()["rows"]
            for line in json.loads(out):
                print(f"recording {'ON ' if recording else 'OFF'} {line}")
            print(f"  (ledger rows written: {rows}, write errors: {hub.ledger.errors})")
            srv.shutdown()
            srv.server_close()
            hub.ledger.close()


if __name__ == "__main__":
    main()
