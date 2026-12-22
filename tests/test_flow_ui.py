"""The flow pages: served, wired, and nothing from the ledger reaches the DOM unescaped (string checks, like
test_ui_features.py; a real browser run is described in docs/audit.md)."""
import json
import re
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from agent_hub import ui, ui_flow
from agent_hub.server import Hub, make_server
from agent_hub.store import Store


class FlowUiTest(unittest.TestCase):
    def test_page_is_the_index_plus_flow(self):
        page = ui_flow.page()
        self.assertIn(ui_flow.FLOW_JS, page)
        self.assertIn(ui_flow.FLOW_CSS, page)
        self.assertLess(page.index("window.flowRoute=function"), page.rindex("window.onpopstate=route;route();"))
        self.assertEqual(page.count("window.onpopstate=route;route();"), 1)
        self.assertEqual(len(page), len(ui.INDEX_HTML) + len(ui_flow.FLOW_JS) + len(ui_flow.FLOW_CSS) + 1)

    def test_index_has_the_hooks(self):
        self.assertIn("if(window.flowRoute&&window.flowRoute())return;", ui.INDEX_HTML)
        self.assertIn("href=\"/flow\"", ui.INDEX_HTML)
        self.assertIn("href=\"/settings\"", ui.INDEX_HTML)
        self.assertIn("'X-Hub-Client':'web-ui'", ui.INDEX_HTML)

    def test_everything_asked_for_is_on_the_page(self):
        js = ui_flow.FLOW_JS
        for marker in ("/api/audit/summary?period=", "/api/audit/entries?", "/api/audit/settings", "/api/audit/verify",
                       "id=\"fgraph\"", "id=\"fmatrix\"", "id=\"fseries\"", "id=\"fentries\"", "id=\"fflags\"",
                       "['1h','1 時間'],['24h','24 時間'],['7d','7 日'],['30d','30 日']", "data-m=\"by_agent\"", "data-m=\"by_kind\"",
                       "data-k=\"failed\"", "data-k=\"flagged\"", "鎖は切れていない", "鎖がここで切れた", "今すぐ確かめる", "X-Hub-Admin",
                       "go('/runs/'+a.dataset.run)"):
            self.assertIn(marker, js, marker)

    def test_no_external_resources(self):
        self.assertFalse(re.findall(r"https?://", ui_flow.FLOW_JS + ui_flow.FLOW_CSS))

    def test_ledger_text_is_escaped_and_never_in_inline_handlers(self):
        js = ui_flow.FLOW_JS
        self.assertFalse(re.findall(r"""on(?:click|change|mouse\w+|load|error)=["']""", js))     # handlers are wired in JS
        # every ${...} that prints a field straight from a ledger row / node / edge goes through esc()
        raw = re.findall(r"\$\{(?:r|e|n|a|k|v)\.(?:src|dst|id|name|host|kind|reach|shared_by|remote|via|cred|recipe|step|reason)\}", js)
        self.assertEqual(raw, [])
        for field in ("e.src", "e.dst", "r.src", "r.dst", "n.id", "a.name", "a.host", "a.kind", "det.tool", "r.reason"):
            self.assertIn(f"esc({field})", js, field)
        self.assertIn("esc(JSON.stringify(det))", js)
        self.assertIn("/^run_[0-9a-f]+$/.test(r.run_id)", js)     # only a well-formed id becomes a link

    def test_served_and_hostile_names_come_back_as_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub(Store(Path(tmp) / "hub.sqlite3"), token=None, read_token=None, reaper=False, scheduler=False)
            srv = make_server("127.0.0.1", 0, hub)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                for path in ("/flow", "/settings", "/"):
                    with urllib.request.urlopen(base + path) as r:
                        body = r.read().decode()
                        self.assertEqual(r.status, 200)
                        self.assertIn("window.flowRoute=function", body)
                evil = '<img src=x onerror=alert(1)>'
                hub.store.heartbeat(evil, "fake", evil)
                hub.orch.start("single", "default", evil, {"prompt": evil, "agent": evil}, evil)
                with urllib.request.urlopen(base + "/api/audit/summary?period=1h") as r:
                    self.assertTrue(r.headers["Content-Type"].startswith("application/json"))
                    s = json.loads(r.read())
                names = {n["id"] for n in s["nodes"]} | {e["src"] for e in s["edges"]}
                self.assertTrue(names)
                self.assertFalse([n for n in names if "<" in n or ">" in n or '"' in n or "=" in n])   # stripped on the way in
            finally:
                srv.shutdown()
                srv.server_close()
                hub.ledger.close()


if __name__ == "__main__":
    unittest.main()
