"""Flow ledger wired into the hub: every route leaves a row, the numbers add up, refusals are kept,
agents cannot change anything, flags, backfill. Fake agents and fake data only."""
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from agent_hub import adapters, audit, flow, mcp_server
from agent_hub.client import HubClient
from agent_hub.runner import AgentWorker
from agent_hub.server import Hub, make_server
from agent_hub.store import Store


class HubCase(unittest.TestCase):
    AGENTS = ("fake-a", "fake-b", "fake-c")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "hub.sqlite3")
        self.hub = Hub(self.store, token="w-key", read_token="r-key", reaper=False, scheduler=False, mcp_token="m-key")
        self.led = self.hub.ledger
        self.srv = make_server("127.0.0.1", 0, self.hub)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.ui = HubClient(self.url, "w-key", headers={"X-Hub-Client": "web-ui"})
        self.workers = []

    def tearDown(self):
        for w in self.workers:
            w.stop.set()
        self.srv.shutdown()
        self.srv.server_close()
        self.led.close()
        self.tmp.cleanup()

    def start_workers(self, names=None):
        rc = HubClient(self.url, "w-key", headers={"X-Hub-Client": "runner@box"})
        for n in names or self.AGENTS:
            w = AgentWorker(rc, "box", {"name": n, "kind": "fake", "delay": 0.01}, 0.1, None)
            w.start()
            self.workers.append(w)
        for _ in range(100):
            if len(self.store.list_agents()) >= len(names or self.AGENTS):
                return
            time.sleep(0.02)

    def wait_run(self, run_id, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            run = self.store.get_run(run_id)
            if run["status"] != "running":
                return run
            time.sleep(0.05)
        self.fail("run did not finish")

    def rows(self, kind=None):
        self.led.flush()
        c = sqlite3.connect(str(self.led.path))
        c.row_factory = sqlite3.Row
        q = "SELECT * FROM flow_ledger" + (" WHERE kind=?" if kind else "") + " ORDER BY seq"
        out = [dict(r) for r in c.execute(q, (kind,) if kind else ())]
        c.close()
        for r in out:
            r["detail"] = json.loads(r["detail"])
        return out

    def http(self, method, path, body=None, token="w-key", headers=None):
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode() if body is not None else None, method=method)
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def mcp(self, tool, args, token="m-key"):
        return self.http("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                          "params": {"name": tool, "arguments": args}}, token=token)


class EveryRouteTest(HubCase):
    def test_recipes_leave_start_create_claim_finish_rows(self):
        self.start_workers()
        specs = {
            "single": {"prompt": "single job " * 9, "agent": "fake-a"},
            "parallel": {"prompt": "parallel job " * 9, "agents": ["fake-a", "fake-b"]},
            "team": {"prompt": "team job " * 9, "members": ["fake-a", "fake-b"], "integrator": "fake-a"},
            "review_panel": {"prompt": "panel job " * 9, "solvers": list(self.AGENTS), "synthesizer": "fake-a", "auto_angles": False},
        }
        runs = {r: self.ui.post("/api/runs", {"recipe": r, "title": "t", "spec": s, "created_by": "web"})["run"] for r, s in specs.items()}
        for run in runs.values():
            self.wait_run(run["id"])
        time.sleep(0.3)
        for recipe, run in runs.items():
            tasks = self.store.list_tasks(run_id=run["id"], limit=500)
            self.assertTrue(tasks)
            mine = [r for r in self.rows() if r["run_id"] == run["id"]]
            kinds = [r["kind"] for r in mine]
            self.assertEqual(kinds.count("run.start"), 1, recipe)
            self.assertEqual(kinds.count("run.finish"), 1, recipe)
            for k in ("task.create", "task.claim", "task.finish"):
                self.assertEqual(sorted(r["task_id"] for r in mine if r["kind"] == k), sorted(t["id"] for t in tasks), f"{recipe} {k}")
            start = next(r for r in mine if r["kind"] == "run.start")
            self.assertEqual((start["src"], start["src_kind"], start["recipe"], start["cred"]), ("web-ui", "human-ui", recipe, "write-token"))
            self.assertEqual(start["req_bytes"], len(specs[recipe]["prompt"].encode()))
            by_task = {t["id"]: t for t in tasks}
            for r in mine:
                if r["kind"] == "task.create":
                    t = by_task[r["task_id"]]
                    self.assertEqual((r["src"], r["dst"], r["dst_host"]), ("web-ui", t["agent"], "box"))
                    self.assertEqual(r["req_bytes"], len(t["prompt"].encode()))
                    self.assertEqual(r["req_sha256"], audit.measure(t["prompt"])[1])
                if r["kind"] == "task.finish":
                    t = by_task[r["task_id"]]
                    self.assertEqual((r["outcome"], r["res_bytes"]), ("ok", len(t["result"].encode())))
                    self.assertGreater(r["detail"]["transcript_msgs"], 0)
        later = [r for r in self.rows("task.create") if r["run_id"] == runs["review_panel"]["id"] and r["step"] == "review"]
        self.assertTrue(later and all(r["detail"].get("upstream") for r in later))   # whose answers were relayed
        self.assertTrue(self.led.verify()["ok"])
        self.assertEqual(self.led.errors, 0)

    def test_numbers_add_up_to_what_the_hub_holds(self):
        self.start_workers()
        ids = [self.ui.post("/api/runs", {"recipe": "parallel", "title": "t", "created_by": "web",
                                          "spec": {"prompt": f"課題その{i} " * (5 + i), "agents": list(self.AGENTS)}})["run"]["id"] for i in range(3)]
        for i in ids:
            self.wait_run(i)
        time.sleep(0.3)
        tasks = self.store.list_tasks(limit=500)
        s = self.ui.get("/api/audit/summary?period=1h")
        edges = {(e["src"], e["dst"]): e for e in s["edges"]}
        for a in self.AGENTS:
            mine = [t for t in tasks if t["agent"] == a]
            e = edges[("web-ui", a)]
            self.assertEqual(e["calls"], len(mine))
            self.assertEqual(e["req_bytes"], sum(len(t["prompt"].encode()) for t in mine))
            self.assertEqual(e["res_bytes"], sum(len((t["result"] or "").encode()) for t in mine))
        self.assertEqual(s["totals"]["calls"], len(tasks))
        self.assertEqual(s["totals"]["req_bytes"], sum(len(t["prompt"].encode()) for t in tasks))
        self.assertEqual(s["totals"]["runs"], 3)
        self.assertEqual(sum(sum(v["bytes"]) for v in s["series"]["by_kind"]["data"].values()),
                         s["totals"]["req_bytes"] + s["totals"]["res_bytes"])
        self.assertEqual(sum(sum(v["calls"]) for v in s["series"]["by_agent"]["data"].values()), len(tasks))
        e = self.ui.get("/api/audit/entries?period=1h&kind=task&dst=fake-b&limit=500")
        self.assertEqual(e["total"], 3 * len([t for t in tasks if t["agent"] == "fake-b"]))
        self.assertTrue(all(r["dst"] == "fake-b" and r["kind"].startswith("task.") for r in e["entries"]))
        self.assertEqual([r["ts"] for r in e["entries"]], sorted((r["ts"] for r in e["entries"]), reverse=True))

    def test_mcp_calls_and_who_started_the_run(self):
        self.start_workers(["fake-a"])
        status, res = self.mcp("dispatch", {"agent": "fake-a", "prompt": "over mcp"})
        self.assertEqual(status, 200)
        run_id = json.loads(res["result"]["content"][0]["text"])["run_id"]
        self.http("POST", "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, token="m-key")
        self.mcp("no_such_tool", {})
        calls = self.rows("mcp.call")
        self.assertEqual([(r["detail"]["method"], r["detail"].get("tool"), r["outcome"]) for r in calls],
                         [("tools/call", "dispatch", "ok"), ("tools/list", None, "ok"), ("tools/call", "no_such_tool", "failed")])
        self.assertTrue(all((r["src"], r["src_kind"], r["cred"], r["via"]) == ("mcp:mcp-token", "mcp-client", "mcp-token", "mcp-http") for r in calls))
        self.assertGreater(calls[0]["req_bytes"], 0)
        self.assertGreater(calls[0]["res_bytes"], 0)
        start = next(r for r in self.rows("run.start") if r["run_id"] == run_id)
        self.assertEqual((start["src"], start["src_kind"], start["via"]), ("mcp:mcp-token", "mcp-client", "mcp-http"))
        self.assertEqual(start["detail"]["declared"], "claude-code-mcp")
        self.assertEqual(next(r for r in self.rows("task.create") if r["run_id"] == run_id)["src"], "mcp:mcp-token")

    def test_internal_marker_cannot_be_faked(self):
        st, _ = self.http("POST", "/api/runs", {"recipe": "single", "title": "t", "spec": {"prompt": "p", "agent": "fake-a"}},
                          headers={"X-Hub-Internal": "guess", "X-Hub-Actor": "web-ui", "X-Hub-Cred": "none"})
        self.assertEqual(st, 201)
        start = self.rows("run.start")[-1]
        self.assertEqual((start["src"], start["src_kind"], start["cred"], start["via"]), ("unknown", "unknown", "write-token", "http-api"))

    def test_wrong_key_and_rejected_calls_are_kept(self):
        self.assertEqual(self.http("GET", "/api/runs", token="nope")[0], 401)
        self.assertEqual(self.http("GET", "/api/runs", token=None)[0], 401)
        self.assertEqual(self.http("POST", "/api/projects", {"name": "x"}, token="r-key")[0], 401)       # read key on a write
        self.assertEqual(self.http("POST", "/api/runs", {"recipe": "single"}, token="m-key")[0], 401)    # mcp key off /mcp
        self.assertEqual(self.http("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, token="nope")[0], 401)
        self.assertEqual(self.http("POST", "/api/runs", {"recipe": "nope", "title": "t", "spec": {}})[0], 400)
        self.assertEqual(self.http("POST", "/api/tasks/task_000000000000/finish", {"status": "done"})[0], 404)
        denied = self.rows("auth.denied")
        self.assertEqual([(r["cred"], r["detail"]["route"], r["detail"]["method"]) for r in denied],
                         [("bad-key", "/api/runs", "GET"), ("no-key", "/api/runs", "GET"), ("read-token", "/api/projects", "POST"),
                          ("mcp-token", "/api/runs", "POST"), ("bad-key", "/mcp", "POST")])
        self.assertTrue(all(r["outcome"] == "refused" and r["src"] == "unknown" and r["remote"] == "127.0.0.1" for r in denied))
        rej = self.rows("api.rejected")
        self.assertEqual([(r["detail"]["status"], r["detail"]["route"]) for r in rej], [(400, "/api/runs"), (404, "/api/tasks/{id}/finish")])
        self.led.flush()
        blob = Path(self.led.path).read_bytes() + Path(str(self.led.path) + "-wal").read_bytes()
        for key in (b"w-key", b"r-key", b"m-key", b"nope"):
            self.assertNotIn(key, blob)

    def test_refusal_flood_is_counted_not_one_row_each(self):
        for _ in range(40):
            self.http("GET", "/api/runs", token="nope")
        self.assertEqual(len(self.rows("auth.denied")), 1)
        key = next(iter(self.led._throttle))
        self.led._throttle[key][0] -= 120          # a minute later...
        self.led.tick()
        rows = self.rows("auth.denied")
        self.assertEqual([r["detail"]["count"] for r in rows], [1, 39])
        s = flow.summary(self.led, "1h")
        self.assertEqual(s["totals"]["refused"], 40)

    def test_refused_by_the_agent_side_is_marked_refused(self):
        def refusing(prompt, workdir, cfg, res):
            yield {"role": "stderr", "content": "not sending this folder", "data": {"refused": "allow_remotes"}}
            res.exit_code = 2
            res.error = "refused by policy"

        adapters.ADAPTERS["refusing"] = refusing
        try:
            rc = HubClient(self.url, "w-key", headers={"X-Hub-Client": "runner@box"})
            w = AgentWorker(rc, "box", {"name": "guarded", "kind": "refusing"}, 0.1, None)
            w.start()
            self.workers.append(w)
            run = self.ui.post("/api/runs", {"recipe": "single", "title": "t", "spec": {"prompt": "p", "agent": "guarded"}, "created_by": "web"})["run"]
            self.assertEqual(self.wait_run(run["id"])["status"], "failed")
        finally:
            adapters.ADAPTERS.pop("refusing", None)
        fin = self.rows("task.finish")[-1]
        self.assertEqual((fin["outcome"], fin["detail"]["refused"], fin["dst"]), ("refused", "allow_remotes", "guarded"))
        self.assertEqual(flow.summary(self.led, "1h")["edges"][0]["refused"], 1)

    def test_other_routes(self):
        # standalone task, claim / finish by hand, cancel, out-of-band message, artifact, agent seen / deleted, schedule
        self.ui.post("/api/agents/heartbeat", {"name": "manual", "kind": "fake", "host": "box"})
        self.ui.post("/api/agents/heartbeat", {"name": "manual", "kind": "fake", "host": "box"})      # no second row
        self.ui.post("/api/agents/heartbeat", {"name": "manual", "kind": "fake", "host": "other-box"})
        task = self.ui.post("/api/tasks", {"prompt": "standalone", "agent": "manual"})["task"]
        got = self.ui.post("/api/tasks/claim", {"agents": ["manual"], "claimed_by": "manual@box"})["task"]
        self.assertEqual(got["id"], task["id"])
        self.ui.post("/api/messages", {"items": [{"task_id": task["id"], "actor": "manual", "role": "assistant", "content": "in band"}]})
        self.ui.post(f"/api/tasks/{task['id']}/finish", {"status": "done", "result": "ok!", "claimed_by": "manual@box",
                                                         "meta": {"usage": {"input_tokens": 11, "output_tokens": 5, "total_cost_usd": 0.25}, "duration_s": 1.5}})
        self.ui.post("/api/messages", {"items": [{"task_id": task["id"], "actor": "someone", "role": "assistant", "content": "after the fact"}]})
        self.ui.post("/api/artifacts", {"name": "note.txt", "content": "artifact body", "task_id": task["id"]})
        run = self.ui.post("/api/runs", {"recipe": "single", "title": "t", "spec": {"prompt": "p", "agent": "manual"}, "created_by": "web"})["run"]
        self.ui.post(f"/api/runs/{run['id']}/cancel", {})
        sch = self.ui.post("/api/schedules", {"title": "s", "recipe": "single", "interval_sec": 3600, "spec": {"prompt": "tick", "agent": "manual"}})["schedule"]
        self.ui.post(f"/api/schedules/{sch['id']}/toggle", {})
        self.hub.run_schedule(self.store.get_schedule(sch["id"]))       # as the scheduler thread does
        self.ui.post(f"/api/schedules/{sch['id']}/delete", {})
        self.ui.post("/api/agents/manual/delete", {})
        rows = self.rows()
        kinds = [r["kind"] for r in rows]
        self.assertEqual([r["detail"].get("was") for r in rows if r["kind"] == "agent.seen"], [None, "fake@box"])
        self.assertEqual(kinds.count("agent.delete"), 1)
        fin = next(r for r in rows if r["kind"] == "task.finish" and r["task_id"] == task["id"])
        self.assertEqual((fin["req_tokens"], fin["res_tokens"], fin["cost_usd"], fin["duration_ms"], fin["res_bytes"]), (11, 5, 0.25, 1500, 3))
        self.assertEqual(fin["detail"]["transcript_msgs"], 1)
        post = [r for r in rows if r["kind"] == "message.post"]
        self.assertEqual(len(post), 1)                                  # only the line that came after the task settled
        self.assertEqual((post[0]["req_bytes"], post[0]["detail"]["why"]), (len("after the fact"), "task is not running"))
        art = next(r for r in rows if r["kind"] == "artifact.add")
        self.assertEqual((art["req_bytes"], art["req_sha256"]), audit.measure("artifact body"))
        cancelled = [r for r in rows if r["run_id"] == run["id"] and r["outcome"] == "cancelled"]
        self.assertEqual(sorted(r["kind"] for r in cancelled), ["run.finish", "task.finish"])
        self.assertEqual(next(r for r in cancelled if r["kind"] == "run.finish")["detail"]["cancelled_by"], "web-ui")
        self.assertEqual([r["detail"]["action"] for r in rows if r["kind"] == "schedule.change"], ["create", "disable", "delete"])
        sched = [r for r in rows if r["kind"] == "run.start" and r["src_kind"] == "scheduler"]
        self.assertEqual([(r["src"], r["verified"], r["via"]) for r in sched], [(f"schedule:{sch['id']}", 1, "internal")])
        self.assertTrue(self.led.verify()["ok"])

    def test_standalone_task_stays_on_its_creators_line(self):
        cli = HubClient(self.url, "w-key", headers={"X-Hub-Client": "hubctl"})
        runner = HubClient(self.url, "w-key", headers={"X-Hub-Client": "runner@box"})
        runner.post("/api/agents/heartbeat", {"name": "solo", "kind": "fake", "host": "box"})
        task = cli.post("/api/tasks", {"prompt": "standalone question", "agent": "solo"})["task"]
        runner.post("/api/tasks/claim", {"agents": ["solo"], "claimed_by": "solo@box"})
        runner.post(f"/api/tasks/{task['id']}/finish", {"status": "done", "result": "answer", "claimed_by": "solo@box"})
        rows = [r for r in self.rows() if r["task_id"] == task["id"]]
        self.assertEqual([(r["kind"], r["src"], r["dst"]) for r in rows],
                         [("task.create", "hubctl", "solo"), ("task.claim", "hubctl", "solo"), ("task.finish", "hubctl", "solo")])
        self.assertEqual(rows[2]["detail"]["by"], "runner@box")
        edges = {(e["src"], e["dst"]): e for e in flow.summary(self.led, "24h")["edges"]}
        e = edges[("hubctl", "solo")]
        self.assertEqual((e["req_bytes"], e["res_bytes"]), (len("standalone question"), len("answer")))
        self.assertNotIn(("runner@box", "solo"), edges)

    def test_successful_write_without_an_event_still_leaves_a_row(self):
        self.ui.post("/api/projects", {"name": "fake-project"})
        self.ui.post("/api/agents/heartbeat", {"name": "solo", "kind": "fake", "host": "box"})
        self.ui.post("/api/agents/heartbeat", {"name": "solo", "kind": "fake", "host": "box"})
        self.ui.post("/api/tasks/claim", {"agents": ["solo"], "claimed_by": "solo@box"})        # nothing to claim
        task = self.ui.post("/api/tasks", {"prompt": "q", "agent": "solo"})["task"]
        self.ui.post("/api/tasks/claim", {"agents": ["solo"], "claimed_by": "solo@box"})
        self.ui.post(f"/api/tasks/{task['id']}/finish", {"status": "done", "result": "first", "claimed_by": "solo@box"})
        late = HubClient(self.url, "w-key", headers={"X-Hub-Client": "runner@stale"})
        late.post(f"/api/tasks/{task['id']}/finish", {"status": "done", "result": "second, ignored by the hub", "claimed_by": "x@y"})
        w = self.rows("api.write")
        self.assertEqual([(r["detail"]["route"], r["outcome"], r["src"]) for r in w],
                         [("/api/projects", "ok", "web-ui"), ("/api/tasks/{id}/finish", "ignored", "runner@stale")])
        self.assertEqual(w[1]["task_id"], task["id"])
        self.assertGreater(w[1]["req_bytes"], 20)
        self.assertIsNone(w[1]["req_sha256"])
        self.assertEqual(len(self.rows("task.finish")), 1)
        self.assertEqual(flow.summary(self.led, "24h")["totals"]["res_bytes"], len("first"))
        edge = {(e["src"], e["dst"]): e for e in flow.summary(self.led, "24h")["edges"]}[("runner@stale", "hub")]
        self.assertEqual((edge["calls"], edge["req_bytes"]), (1, w[1]["req_bytes"]))

    def test_claim_delivered_before_the_creation_event_keeps_the_creator(self):
        task = self.store.create_task("default", "t", "p", "solo")      # no listener call order is promised:
        claimed = self.store.claim_next(["solo"], "solo@box")           # replay the two events the wrong way round
        self.led.flush()
        force_clear = [self.led._seen.clear(), self.led._origins.clear()]
        del force_clear
        tid2 = "task_feedfacefeed"
        with audit.acting(audit.Ctx(client="runner@box", cred="write-token")):
            self.led.on_event({"event": "task", "task": {**claimed, "id": tid2}})
        with audit.acting(audit.Ctx(client="hubctl", cred="write-token")):
            self.led.on_event({"event": "task", "task": {**task, "id": tid2}})
        with audit.acting(audit.Ctx(client="runner@box", cred="write-token")):
            self.led.on_event({"event": "task", "task": {**claimed, "id": tid2, "status": "done", "result": "r"}})
        got = [(r["kind"], r["src"]) for r in self.rows() if r["task_id"] == tid2]
        self.assertEqual(got, [("task.claim", "unknown"), ("task.create", "hubctl"), ("task.finish", "hubctl")])

    def test_task_claimed_at_once_still_has_its_create_row(self):
        stop = threading.Event()

        def grab():
            while not stop.is_set():
                self.store.claim_next(["racer"], "racer@box")
        th = [threading.Thread(target=grab, daemon=True) for _ in range(3)]
        for t in th:
            t.start()
        ids = [self.store.create_task("default", "t", "p", "racer")["id"] for _ in range(150)]
        stop.set()
        for t in th:
            t.join()
        self.assertEqual(sorted(r["task_id"] for r in self.rows("task.create")), sorted(ids))

    def test_run_finished_twice_across_a_restart_has_one_row(self):
        run = self.ui.post("/api/runs", {"recipe": "single", "title": "t", "spec": {"prompt": "p", "agent": "nobody"}, "created_by": "web"})["run"]
        self.ui.post(f"/api/runs/{run['id']}/cancel", {})
        self.assertEqual(len(self.rows("run.finish")), 1)
        self.led._runs.clear()          # as after a restart: nothing in memory
        self.led.on_event({"event": "run", "run": self.store.get_run(run["id"])})
        self.assertEqual(len(self.rows("run.finish")), 1)
        self.assertEqual(self.led._run_info(run["id"])["src"], "web-ui")

    def test_lost_task_requeue_is_a_row(self):
        self.ui.post("/api/agents/heartbeat", {"name": "ghost", "kind": "fake", "host": "box"})
        task = self.ui.post("/api/tasks", {"prompt": "p", "agent": "ghost"})["task"]
        self.ui.post("/api/tasks/claim", {"agents": ["ghost"], "claimed_by": "ghost@box"})
        self.assertEqual(self.hub.reap_lost_tasks(agent_grace=0), [task["id"]])
        r = self.rows("task.requeue")
        self.assertEqual([(x["src"], x["dst"], x["outcome"], x["verified"]) for x in r], [("hub", "ghost", "requeued", 1)])

    def test_reads_become_one_summary_row_per_caller(self):
        for _ in range(5):
            self.ui.get("/api/runs")
        HubClient(self.url, "r-key").get("/api/agents")
        self.assertEqual(self.rows("read.summary"), [])
        self.assertEqual(self.led.flush_reads(), 2)
        rows = {r["src"]: r for r in self.rows("read.summary")}
        self.assertEqual((rows["web-ui"]["detail"]["requests"], rows["web-ui"]["cred"]), (5, "write-token"))
        self.assertEqual(rows["web-ui"]["res_bytes"], 5 * len(json.dumps({"runs": []})))
        self.assertEqual((rows["unknown"]["detail"]["requests"], rows["unknown"]["cred"]), (1, "read-token"))


    def test_live_stream_is_counted_while_it_flows(self):
        import socket
        sock = socket.create_connection(("127.0.0.1", self.srv.server_address[1]))
        sock.sendall(b"GET /api/stream HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer r-key\r\nX-Hub-Client: watcher\r\n\r\n")
        sock.settimeout(5)
        buf = b""
        while b": connected" not in buf:
            buf += sock.recv(4096)
        self.ui.post("/api/messages", {"items": [{"run_id": "run_000000000000", "actor": "x", "role": "assistant", "content": "L" * 3000}]})
        while b"LLLL" not in buf:
            buf += sock.recv(65536)
        self.led.flush_reads()                          # the stream is still open
        row = next(r for r in self.rows("read.summary") if r["cred"] == "read-token")
        self.assertEqual((row["src"], row["detail"]["requests"]), ("watcher", 1))
        self.assertGreater(row["res_bytes"], 3000)
        self.assertIn("/api/stream", row["detail"]["routes"])
        sock.close()

    def test_two_finishes_at_once_make_one_row(self):
        run = self.hub.orch.start("single", "default", "t", {"prompt": "p", "agent": "x"}, "web")
        done = self.store.get_run(run["id"])
        done["status"] = "done"
        ts = [threading.Thread(target=self.led.on_event, args=({"event": "run", "run": dict(done)},)) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(len([r for r in self.rows("run.finish") if r["run_id"] == run["id"]]), 1)

    def test_burst_counts_an_mcp_dispatch_once(self):
        self.start_workers(["fake-a"])
        for _ in range(4):
            self.mcp("dispatch", {"agent": "fake-a", "prompt": "p", "wait": False})
        self.led.set_settings({"flag_burst_count": 5})
        e = flow.entries(self.led, "1h", flagged=True)
        self.assertEqual(e["total"], 0)                 # 4 calls (not 8 because each also starts a run)
        self.mcp("dispatch", {"agent": "fake-a", "prompt": "p", "wait": False})
        self.assertGreaterEqual(flow.entries(self.led, "1h", flagged=True)["total"], 5)


class CallerTest(HubCase):
    def test_call_from_inside_a_task_is_an_agent_call_with_depth(self):
        self.ui.post("/api/agents/heartbeat", {"name": "worker-1", "kind": "fake", "host": "box"})
        self.ui.post("/api/agents/heartbeat", {"name": "worker-2", "kind": "fake", "host": "box"})
        r0 = self.ui.post("/api/runs", {"recipe": "single", "title": "t", "spec": {"prompt": "p0", "agent": "worker-1"}, "created_by": "web"})["run"]
        t0 = self.store.list_tasks(run_id=r0["id"])[0]
        inside = HubClient(self.url, "w-key", headers={"X-Hub-Client": "worker-1", "X-Hub-Parent-Task": t0["id"]})
        r1 = inside.post("/api/runs", {"recipe": "single", "title": "t", "spec": {"prompt": "p1", "agent": "worker-2"}, "created_by": "hubctl"})["run"]
        t1 = self.store.list_tasks(run_id=r1["id"])[0]
        deeper = HubClient(self.url, "w-key", headers={"X-Hub-Client": "worker-2", "X-Hub-Parent-Task": t1["id"]})
        r2 = deeper.post("/api/runs", {"recipe": "single", "title": "t", "spec": {"prompt": "p2", "agent": "worker-1"}, "created_by": "hubctl"})["run"]
        starts = {r["run_id"]: r for r in self.rows("run.start")}
        self.assertEqual([(starts[i]["src"], starts[i]["src_kind"], starts[i]["detail"]["depth"]) for i in (r0["id"], r1["id"], r2["id"])],
                         [("web-ui", "human-ui", 0), ("worker-1", "agent", 1), ("worker-2", "agent", 2)])
        self.assertEqual(starts[r2["id"]]["detail"]["parent_run"], r1["id"])
        self.assertTrue(all(r["verified"] == 0 for r in starts.values()))
        e = self.ui.get("/api/audit/entries?period=1h&flagged=1")
        self.assertEqual([(r["run_id"], r["flags"]) for r in e["entries"]], [(r2["id"], ["chain"])])
        s = self.ui.get("/api/audit/summary?period=1h")
        self.assertIn(("worker-1", "worker-2"), {(x["src"], x["dst"]) for x in s["edges"]})     # agent -> agent
        self.assertEqual(self.store.get_run(r2["id"])["status"], "running")                     # flagged, not stopped

    def test_runner_env_names_the_agent_and_task(self):
        seen = {}

        def spy(prompt, workdir, cfg, res):
            seen.update(cfg.get("env") or {})
            res.final = "done"
            res.exit_code = 0
            yield {"role": "result", "content": "done", "data": {}}

        adapters.ADAPTERS["spy"] = spy
        try:
            w = AgentWorker(HubClient(self.url, "w-key"), "box", {"name": "spy-1", "kind": "spy", "env": {"KEEP": "1"}}, 0.1, None)
            w.start()
            self.workers.append(w)
            run = self.ui.post("/api/runs", {"recipe": "single", "title": "t", "spec": {"prompt": "p", "agent": "spy-1"}})["run"]
            self.wait_run(run["id"])
        finally:
            adapters.ADAPTERS.pop("spy", None)
        self.assertEqual(seen, {"KEEP": "1", "HUB_CLIENT": "spy-1", "HUB_PARENT_TASK": self.store.list_tasks(run_id=run["id"])[0]["id"]})

    def test_client_reads_identity_from_env(self):
        os.environ["HUB_CLIENT"], os.environ["HUB_PARENT_TASK"] = "env-agent", "task_abc"
        try:
            self.assertEqual(HubClient(self.url, "w-key").headers, {"X-Hub-Client": "env-agent", "X-Hub-Parent-Task": "task_abc"})
        finally:
            del os.environ["HUB_CLIENT"], os.environ["HUB_PARENT_TASK"]
        self.assertEqual(HubClient(self.url, "w-key").headers, {})

    def test_unknown_caller_stays_unknown(self):
        HubClient(self.url, "w-key").post("/api/runs", {"recipe": "single", "title": "t", "spec": {"prompt": "p", "agent": "x"}})
        HubClient(self.url, "w-key").post("/api/runs", {"recipe": "single", "title": "t", "spec": {"prompt": "p", "agent": "x"}, "created_by": "<b>night-script</b>"})
        starts = self.rows("run.start")
        self.assertEqual([(r["src"], r["src_kind"]) for r in starts], [("unknown", "unknown"), ("bnight-script/b", "client")])
        self.assertEqual(flow.summary(self.led, "1h")["totals"]["unknown_caller"], 1)


class AgentsCannotChangeTest(HubCase):
    def test_no_mcp_tool_touches_the_ledger(self):
        names = [t[0] for t in mcp_server.TOOLS]
        self.assertFalse([n for n in names if "audit" in n or "ledger" in n or "flow" in n or "setting" in n])

    def test_no_route_edits_or_deletes_rows(self):
        self.ui.post("/api/runs", {"recipe": "single", "title": "t", "spec": {"prompt": "p", "agent": "x"}})
        before = self.rows()
        for method, path in (("DELETE", "/api/audit/entries"), ("POST", "/api/audit/entries"), ("DELETE", "/api/audit/entries/1"),
                             ("POST", "/api/audit/summary"), ("POST", "/api/audit/head"), ("DELETE", "/api/audit/settings"),
                             ("POST", "/api/audit/backfill"), ("POST", "/api/audit/prune"), ("DELETE", "/api/audit/verify")):
            self.assertEqual(self.http(method, path, {})[0], 404, f"{method} {path}")
        self.assertEqual(self.rows()[:len(before)], before)
        self.assertTrue(self.led.verify()["ok"])

    def test_settings_only_from_the_human_ui(self):
        ch = {"changes": {"flag_burst_count": 3}}
        self.ui.post("/api/agents/heartbeat", {"name": "worker-1", "kind": "fake", "host": "box"})
        t = self.ui.post("/api/tasks", {"prompt": "p", "agent": "worker-1"})["task"]
        self.assertEqual(self.http("POST", "/api/audit/settings", ch, token="m-key")[0], 401)
        self.assertEqual(self.http("POST", "/api/audit/settings", ch, token="r-key")[0], 401)
        self.assertEqual(self.http("POST", "/api/audit/settings", ch, headers={"X-Hub-Client": "worker-1"})[0], 403)
        self.assertEqual(self.http("POST", "/api/audit/settings", ch, headers={"X-Hub-Client": "web-ui", "X-Hub-Parent-Task": t["id"]})[0], 403)
        self.assertEqual(self.http("POST", "/api/audit/settings", ch, headers={"X-Hub-Client": "runner@box"})[0], 403)
        self.assertEqual(self.http("POST", "/api/audit/settings", ch, headers={
            "X-Hub-Internal": self.hub.internal_secret, "X-Hub-Actor": "mcp:mcp-token", "X-Hub-Cred": "mcp-token"})[0], 403)
        self.assertEqual(self.led.settings()["flag_burst_count"], audit.DEFAULTS["flag_burst_count"])
        refused = [r for r in self.rows("settings.change") if r["outcome"] == "refused"]
        self.assertEqual(len(refused), 4)
        self.assertEqual(refused[0]["detail"]["keys"], ["flag_burst_count"])
        st, body = self.http("POST", "/api/audit/settings", ch, headers={"X-Hub-Client": "web-ui"})
        self.assertEqual((st, body["settings"]["flag_burst_count"]), (200, 3))
        ok = [r for r in self.rows("settings.change") if r["outcome"] == "ok"]
        self.assertEqual([(r["src"], r["detail"]["key"], r["detail"]["old"], r["detail"]["new"]) for r in ok],
                         [("web-ui", "flag_burst_count", audit.DEFAULTS["flag_burst_count"], 3)])
        self.assertEqual(self.http("POST", "/api/audit/settings", {"changes": {"retention_days": 1}}, headers={"X-Hub-Client": "web-ui"})[0], 400)

    def test_admin_key_when_set(self):
        self.hub.admin_token = "a-key"
        ch = {"changes": {"recording": False}}
        self.assertEqual(self.http("POST", "/api/audit/settings", ch, headers={"X-Hub-Client": "web-ui"})[0], 403)
        self.assertEqual(self.http("POST", "/api/audit/settings", ch, headers={"X-Hub-Client": "web-ui", "X-Hub-Admin": "wrong"})[0], 403)
        self.assertTrue(self.led.settings()["recording"])
        self.assertEqual(self.http("POST", "/api/audit/settings", ch, headers={"X-Hub-Client": "web-ui", "X-Hub-Admin": "a-key"})[0], 200)
        self.assertFalse(self.led.settings()["recording"])
        st, body = self.http("GET", "/api/audit/settings", token="r-key")
        self.assertEqual((st, body["admin_required"]), (200, True))
        self.assertNotIn("a-key", json.dumps(body))
        self.assertNotIn("w-key", json.dumps(body))

    def test_settings_page_shows_fences_but_no_key(self):
        self.ui.post("/api/agents/heartbeat", {"name": "g", "kind": "grok", "host": "box",
                                               "meta": {"sandbox": "strict", "allow_remotes": ["example\\.com[:/]team/"]}})
        self.ui.post("/api/agents/heartbeat", {"name": "old", "kind": "claude", "host": "box", "meta": {"model": "m"}})
        body = self.ui.get("/api/audit/settings")
        p = body["permissions"]
        agents = {a["name"]: a for a in p["agents"]}
        self.assertEqual((agents["g"]["sandbox"], agents["g"]["allow_remotes"], agents["g"]["reported"]), ("strict", ["example\\.com[:/]team/"], True))
        self.assertEqual((agents["old"]["sandbox"], agents["old"]["reported"]), (None, False))
        self.assertEqual({k["name"]: k["set"] for k in p["keys"]},
                         {"HUB_TOKEN": True, "HUB_READ_TOKEN": True, "HUB_MCP_TOKEN": True, "HUB_ADMIN_TOKEN": False, "OAuth (/mcp)": False})
        for key in ("w-key", "r-key", "m-key"):
            self.assertNotIn(key, json.dumps(body))

    def test_verify_now_and_head(self):
        self.ui.post("/api/runs", {"recipe": "single", "title": "t", "spec": {"prompt": "p", "agent": "x"}})
        head = self.ui.get("/api/audit/head")
        st, body = self.http("POST", "/api/audit/verify", {"witness": [{"seq": head["seq"], "hash": head["hash"]}]})
        self.assertEqual((st, body["verify"]["ok"], body["verify"]["witness"]["mismatch"]), (200, True, []))
        st, body = self.http("POST", "/api/audit/verify", {"witness": [{"seq": head["seq"], "hash": "0" * 64}]})
        self.assertFalse(body["verify"]["ok"])
        self.assertEqual(self.http("GET", "/api/audit/verify", token="r-key")[1]["verify"]["ok"], False)


def synth(ts, kind="run.start", src="caller", dst="hub", src_kind="client", **kw):
    row = {f: None for f in audit.FIELDS}
    row.update(seq=kw.pop("seq", 0), ts=ts, kind=kind, src=src, dst=dst, src_kind=src_kind, outcome="ok", run_id=kw.pop("run_id", "run_x"),
               detail=kw.pop("detail", {}), origin="live")
    row.update(kw)
    return row


def iso(epoch):
    return flow._iso(epoch)


class FlagsTest(unittest.TestCase):
    S = dict(audit.DEFAULTS)

    def noon(self):
        t = time.localtime()
        return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 12, 0, 0, 0, 0, -1))

    def flags(self, rows, **over):
        flow.compute_flags(rows, {**self.S, **over})
        return [r["flags"] for r in rows]

    def test_chain_depth(self):
        rows = [synth(iso(self.noon()), detail={"depth": d}) for d in (0, 1, 2, 3)]
        self.assertEqual(self.flags(rows), [[], [], ["chain"], ["chain"]])
        self.assertEqual(self.flags(rows, flag_chain_depth=1), [[], ["chain"], ["chain"], ["chain"]])

    def test_burst_marks_only_the_crowded_pair(self):
        t = self.noon()
        rows = [synth(iso(t + i), "task.create", dst="agent-a", task_id=f"t{i}") for i in range(20)]
        rows += [synth(iso(t + 30 + i * 400), "task.create", dst="agent-b") for i in range(19)]
        rows.sort(key=lambda r: r["ts"])
        self.flags(rows)
        self.assertEqual({r["dst"] for r in rows if "burst" in r["flags"]}, {"agent-a"})
        self.assertEqual(sum("burst" in r["flags"] for r in rows), 20)
        self.assertEqual(sum("burst" in f for f in self.flags([r for r in rows if r["dst"] == "agent-a"][:19])), 0)

    def test_burst_counts_coalesced_refusals(self):
        rows = [synth(iso(self.noon()), "auth.denied", src="unknown", detail={"count": 39})]
        self.assertEqual(self.flags(rows), [["burst"]])

    def test_size_far_above_usual(self):
        t = self.noon()
        rows = [synth(iso(t + i), "task.create", dst="agent-a", req_bytes=10_000) for i in range(8)]
        rows.append(synth(iso(t + 20), "task.create", dst="agent-a", req_bytes=99_000))      # < 10x
        rows.append(synth(iso(t + 21), "task.create", dst="agent-a", req_bytes=120_000))     # 12x the usual
        rows.append(synth(iso(t + 22), "task.finish", dst="agent-a", res_bytes=2_000_000))   # huge on its own
        rows.append(synth(iso(t + 23), "task.create", dst="agent-new", req_bytes=400_000))   # no baseline yet
        f = self.flags(rows)
        self.assertEqual(f[8:], [[], ["size"], ["size"], []])
        self.assertEqual(rows[9]["detail"]["usual_bytes"], 10_000)

    def test_size_uses_the_exact_median(self):
        t = self.noon()
        sizes = [1, 2, 5000, 5001, 6000, 50_000]        # median 5000.5 -> ten times is 50005, not 50000
        rows = [synth(iso(t + i), "task.create", dst="agent-a", req_bytes=b) for i, b in enumerate(sizes)]
        self.assertEqual(self.flags(rows)[-1], [])
        rows = [synth(iso(t + i), "task.create", dst="agent-a", req_bytes=b) for i, b in enumerate(sizes[:-1] + [50_005])]
        self.assertEqual(self.flags(rows)[-1], ["size"])

    def test_night_only_for_non_human_non_scheduler(self):
        t = self.noon()
        night, day = iso(t - 9 * 3600), iso(t)       # 03:00 and 12:00 local
        rows = [synth(night, src_kind="agent"), synth(night, src_kind="unknown"), synth(night, src_kind="human-ui"),
                synth(night, src_kind="scheduler"), synth(day, src_kind="agent"), synth(night, "task.finish", src_kind="agent"),
                synth(night, "mcp.call", src_kind="mcp-client", detail={"method": "tools/call"}),
                synth(night, "mcp.call", src_kind="mcp-client", detail={"method": "tools/list"})]
        self.assertEqual(self.flags(rows), [["night"], ["night"], [], [], [], [], ["night"], []])
        self.assertEqual(self.flags([synth(night, src_kind="agent")], flag_night_start=22, flag_night_end=5), [["night"]])
        self.assertEqual(self.flags([synth(day, src_kind="agent")], flag_night_start=22, flag_night_end=5), [[]])


class BackfillTest(unittest.TestCase):
    def test_backfill_marks_rows_and_stays_out_of_the_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "hub.sqlite3")
            store.heartbeat("old-a", "fake", "box")
            old = store.create_run("default", "t", "single", {"prompt": "an old prompt"}, "hubctl")
            ot = store.create_task("default", "t", "an old prompt", "old-a", run_id=old["id"], step="run")
            store.claim_next(["old-a"], "old-a@box")
            store.finish_task(ot["id"], "done", "an old answer", None, {"usage": {"input_tokens": 4, "output_tokens": 2}, "duration_s": 2})
            store.update_run(old["id"], status="done", summary="an old answer")
            pending = store.create_task("default", "t", "never ran", "old-a")
            hub = Hub(store, token=None, read_token=None, reaper=False, scheduler=False)      # the ledger starts only now
            led = hub.ledger
            new = hub.orch.start("single", "default", "t", {"prompt": "a new prompt", "agent": "old-a"}, "web")
            live_before = led.verify()
            out = flow.backfill(led.path, store.db_path)
            self.assertEqual(out, {"rows": 5, "runs": 1, "tasks": 2, "skipped_live_runs": 1, "skipped_live_tasks": 1})
            self.assertEqual(flow.backfill(led.path, store.db_path)["rows"], 5)             # again: rebuilt, not doubled
            after = led.verify()
            self.assertEqual((after["rows"], after["head_hash"], after["ok"]), (live_before["rows"], live_before["head_hash"], True))
            e = flow.entries(led, "30d", limit=500)["entries"]
            back = [r for r in e if r["origin"] == "backfill"]
            self.assertEqual(sorted(r["kind"] for r in back), ["run.finish", "run.start", "task.create", "task.create", "task.finish"])
            self.assertTrue(all(r["detail"]["backfilled"] and r["via"] == "backfill" and r["id"].startswith("B") and not r["hash"] for r in back))
            self.assertFalse([r for r in back if r["run_id"] == new["id"]])
            fin = next(r for r in back if r["kind"] == "task.finish")
            self.assertEqual((fin["src"], fin["src_kind"], fin["dst"], fin["res_bytes"], fin["req_tokens"], fin["res_tokens"], fin["duration_ms"]),
                             ("hubctl", "cli", "old-a", len("an old answer"), 4, 2, 2000))
            self.assertEqual(next(r for r in back if r["task_id"] == pending["id"])["src"], "unknown")
            s = flow.summary(led, "30d")
            self.assertEqual(s["totals"]["backfilled"], 5)
            self.assertEqual(s["totals"]["calls"], 3)       # 2 old tasks + 1 live, none twice
            blob = b"".join(p.read_bytes() for p in Path(tmp).iterdir() if p.name.startswith("audit"))
            self.assertNotIn(b"an old prompt", blob)
            self.assertEqual(flow.main(["--data-dir", tmp, "verify"]), 0)
            self.assertEqual(flow.main(["--data-dir", tmp, "head"]), 0)
            led.close()

    def test_task_made_before_the_ledger_and_finished_after(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "hub.sqlite3")
            run = store.create_run("default", "t", "single", {"prompt": "early"}, "hubctl")
            task = store.create_task("default", "t", "early", "old-a", run_id=run["id"], step="run")
            store.claim_next(["old-a"], "old-a@box")
            hub = Hub(store, token=None, read_token=None, reaper=False, scheduler=False)      # the ledger starts here
            hub.orch.on_task_finished(store.finish_task(task["id"], "done", "late answer"))
            out = flow.backfill(hub.ledger.path, store.db_path)
            self.assertEqual(out["rows"], 2)            # run.start + task.create; the two finishes are live
            e = flow.entries(hub.ledger, "30d", limit=500)["entries"]
            self.assertEqual(sorted((r["kind"], r["origin"]) for r in e if r["kind"] != "agent.seen"),
                             [("run.finish", "live"), ("run.start", "backfill"), ("task.create", "backfill"), ("task.finish", "live")])
            s = flow.summary(hub.ledger, "30d")
            self.assertEqual((s["totals"]["calls"], s["totals"]["res_bytes"]), (1, len("late answer")))
            hub.ledger.close()


    def test_event_recorded_live_while_the_backfill_ran_is_counted_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "hub.sqlite3")
            task = store.create_task("default", "t", "early", "old-a")
            store.claim_next(["old-a"], "old-a@box")
            store.finish_task(task["id"], "done", "answer")
            led = audit.Ledger(Path(tmp) / "audit.sqlite3", store)
            self.assertEqual(flow.backfill(led.path, store.db_path)["rows"], 2)
            # the same finish also arrives live (it happened during the backfill's scan)
            led.append("task.finish", src="unknown", src_kind="unknown", dst="old-a", task_id=task["id"], outcome="ok", res="answer")
            e = [r for r in flow.entries(led, "30d", limit=500)["entries"] if r["kind"] == "task.finish"]
            self.assertEqual([r["origin"] for r in e], ["live"])
            self.assertEqual(flow.summary(led, "30d")["totals"]["res_bytes"], len("answer"))
            self.assertEqual(flow.backfill(led.path, store.db_path)["rows"], 1)
            led.close()

if __name__ == "__main__":
    unittest.main()
