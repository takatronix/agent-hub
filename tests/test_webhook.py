import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from agent_hub import mcp_server
from agent_hub.adapters import AdapterResult, run_webhook
from agent_hub.client import HubClient
from agent_hub.runner import AgentWorker
from agent_hub.server import Hub, make_server
from agent_hub.store import Store


class WebhookAgentTest(unittest.TestCase):
    """kind=webhook: the runner POSTs the task, the bot answers later with the MCP tool submit_result."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.sqlite3")
        self.srv = make_server("127.0.0.1", 0, Hub(self.store, token="w", read_token=None, reaper=False, scheduler=False))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.client = HubClient(f"http://127.0.0.1:{self.srv.server_address[1]}", "w")
        self.received, self.on_task = [], None
        case = self

        class Bot(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                ok = self.headers.get("Authorization") == "Bearer s3cret"
                self.send_response(200 if ok else 401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                if ok:
                    case.received.append(body)
                    if case.on_task:
                        threading.Thread(target=case.on_task, args=(body,), daemon=True).start()

            def log_message(self, *a):
                pass

        self.bot = HTTPServer(("127.0.0.1", 0), Bot)
        threading.Thread(target=self.bot.serve_forever, daemon=True).start()
        os.environ["TEST_HOOK_SECRET"] = "s3cret"
        self.cfg = {"name": "bot", "kind": "webhook", "url": f"http://127.0.0.1:{self.bot.server_address[1]}/h",
                    "secret_env": "TEST_HOOK_SECRET", "timeout": 30}

    def tearDown(self):
        os.environ.pop("TEST_HOOK_SECRET", None)
        for s in (self.bot, self.srv):
            s.shutdown()
            s.server_close()
        self.tmp.cleanup()

    def _submit(self, **args):
        res = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": "submit_result", "arguments": args}}, client=self.client)["result"]
        return bool(res.get("isError")), res["content"][0]["text"]

    def _claimed(self, agent, kind):
        self.store.heartbeat(agent, kind, "h", "idle", None, None)
        tid = self.client.post("/api/tasks", {"agent": agent, "prompt": "hi"})["task"]["id"]
        self.client.post("/api/tasks/claim", {"agents": [agent], "claimed_by": f"{agent}@h", "wait": 0})
        return tid

    def test_end_to_end(self):
        self.on_task = lambda b: (time.sleep(0.3), self._submit(task_id=b["task_id"], result="42"))
        w = AgentWorker(self.client, "h", self.cfg, 0.1, None)
        w.start()
        tid = self.client.post("/api/tasks", {"agent": "bot", "prompt": "6*7?"})["task"]["id"]
        deadline = time.time() + 25
        while time.time() < deadline and (self.store.get_task(tid)["status"] != "done" or w.current):
            time.sleep(0.1)
        w.stop.set()
        self.assertEqual(self.store.get_task(tid)["result"], "42")
        self.assertIsNone(w.current)  # the runner let go of the task and can take the next one
        self.assertEqual([b["prompt"] for b in self.received], ["6*7?"])

    def test_submit_is_limited_to_running_webhook_tasks(self):
        other = self._claimed("codex-x", "codex")
        self.assertTrue(self._submit(task_id=other, result="forged")[0])
        self.assertEqual(self.store.get_task(other)["status"], "running")
        mine = self._claimed("bot", "webhook")
        self.assertTrue(self._submit(task_id=mine)[0])
        self.assertFalse(self._submit(task_id=mine, error="no access")[0])
        self.assertEqual(self.store.get_task(mine)["error"], "no access")
        self.assertTrue(self._submit(task_id=mine, result="late")[0])
        self.assertEqual(self.store.get_task(mine)["status"], "failed")

    def test_adapter_failures(self):
        for patch, word in (({"secret": "wrong"}, "401"), ({"timeout": 0}, "no submit_result"), ({"url": "http://127.0.0.1:1/"}, "unreachable")):
            res = AdapterResult()
            msgs = list(run_webhook("p", None, {**self.cfg, "task_id": "t", **patch}, res))
            self.assertEqual(res.exit_code, 1)
            self.assertIn(word, msgs[-1]["content"])


if __name__ == "__main__":
    unittest.main()
