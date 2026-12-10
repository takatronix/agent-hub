import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

from agent_hub.server import Hub, make_server
from agent_hub.store import Store


class McpHttpTest(unittest.TestCase):
    """POST /mcp: the stdio MCP tools over Streamable HTTP (stateless, JSON responses) for remote clients like Grok."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.sqlite3")
        self.hub = Hub(self.store, token="write-tok", read_token="read-tok", reaper=False, scheduler=False,
                       mcp_token="mcp-tok", mcp_max_wait=1.0)
        self.srv = make_server("127.0.0.1", 0, self.hub)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.store.heartbeat("fake-x", "fake", "h", "idle", None, None)

    def tearDown(self):
        self.srv.shutdown()
        self.tmp.cleanup()

    def _req(self, method, body=None, token="mcp-tok", path="/mcp", raw=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=15)
        data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else b"")
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Content-Length": str(len(data))}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        conn.request(method, path, data, headers)
        r = conn.getresponse()
        out = r.read()
        conn.close()
        return r, (json.loads(out) if out else None)

    @staticmethod
    def _rpc(method, params=None, rid=1):
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if rid is not None:
            msg["id"] = rid
        return msg

    def test_initialize_and_tools_list(self):
        r, res = self._req("POST", self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}))
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("Content-Type"), "application/json; charset=utf-8")
        self.assertEqual(res["result"]["serverInfo"]["name"], "agent-hub")
        self.assertEqual(res["result"]["protocolVersion"], "2025-06-18")
        r, res = self._req("POST", self._rpc("tools/list", rid=2))
        self.assertEqual(r.status, 200)
        names = [t["name"] for t in res["result"]["tools"]]
        self.assertEqual(len(names), 11)
        self.assertIn("dispatch", names)

    def test_notification_is_202_without_body(self):
        r, res = self._req("POST", self._rpc("notifications/initialized", rid=None))
        self.assertEqual(r.status, 202)
        self.assertIsNone(res)
        # keep-alive still fine afterwards
        r, res = self._req("POST", self._rpc("ping", rid=3))
        self.assertEqual(r.status, 200)
        self.assertEqual(res["result"], {})

    def test_tools_call_hits_the_hub_itself(self):
        r, res = self._req("POST", self._rpc("tools/call", {"name": "list_agents", "arguments": {"include_offline": True}}))
        self.assertEqual(r.status, 200)
        text = res["result"]["content"][0]["text"]
        self.assertIn("fake-x", text)
        self.assertNotIn("isError", res["result"])

    def test_blocking_tool_is_capped_and_hints(self):
        r, res = self._req("POST", self._rpc("tools/call", {"name": "dispatch", "arguments": {"agent": "fake-x", "prompt": "hi"}}))
        self.assertEqual(r.status, 200)
        out = json.loads(res["result"]["content"][0]["text"])
        self.assertEqual(out["status"], "running")  # nobody claims the task: the 1s cap returns it still running
        self.assertIn("wait_run", out["hint"])
        self.assertEqual(self.store.get_run(out["run_id"])["status"], "running")

    def test_batch(self):
        body = [self._rpc("ping", rid=1), self._rpc("notifications/initialized", rid=None), self._rpc("ping", rid=2)]
        r, res = self._req("POST", body)
        self.assertEqual(r.status, 200)
        self.assertEqual([m["id"] for m in res], [1, 2])

    def test_auth(self):
        self.assertEqual(self._req("POST", self._rpc("ping"), token=None)[0].status, 401)
        self.assertEqual(self._req("POST", self._rpc("ping"), token="read-tok")[0].status, 401)
        self.assertEqual(self._req("POST", self._rpc("ping"), token="write-tok")[0].status, 200)
        self.assertEqual(self._req("POST", self._rpc("ping"), token="mcp-tok")[0].status, 200)
        # the MCP token opens nothing else
        self.assertEqual(self._req("GET", token="mcp-tok", path="/api/agents")[0].status, 401)
        self.assertEqual(self._req("POST", {"recipe": "single", "title": "t", "spec": {}}, token="mcp-tok", path="/api/runs")[0].status, 401)

    def test_methods_and_bad_json(self):
        r, _ = self._req("GET")
        self.assertEqual(r.status, 405)
        self.assertEqual(r.getheader("Allow"), "POST")
        r, _ = self._req("DELETE")
        self.assertEqual(r.status, 405)
        r, res = self._req("POST", raw=b"{not json")
        self.assertEqual(r.status, 400)
        self.assertEqual(res["error"]["code"], -32700)
        r, res = self._req("POST", raw=b"[]")
        self.assertEqual(r.status, 400)
        self.assertEqual(res["error"]["code"], -32600)
        r, res = self._req("POST", self._rpc("nope", rid=9))
        self.assertEqual(r.status, 200)
        self.assertEqual(res["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
