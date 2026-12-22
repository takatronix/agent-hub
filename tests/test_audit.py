"""Flow ledger core: the hash chain, what verify() finds, append-only, settings, no bodies. Fake data only."""
import queue
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from agent_hub import audit
from agent_hub.audit import DEFAULTS, Ctx, Ledger, verify_file


def raw(path):
    c = sqlite3.connect(str(path), isolation_level=None)
    c.row_factory = sqlite3.Row
    return c


def rows_of(path, kind):
    c = raw(path)
    out = [dict(r) for r in c.execute("SELECT * FROM flow_ledger WHERE kind=? ORDER BY seq", (kind,))]
    c.close()
    return out


def force(path, sql, args=()):
    """What someone with write access to the file could do: drop the guards, then edit."""
    c = raw(path)
    c.execute("DROP TRIGGER IF EXISTS flow_no_update")
    c.execute("DROP TRIGGER IF EXISTS flow_no_delete")
    c.execute(sql, args)
    c.close()


class ChainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "audit.sqlite3"
        self.led = Ledger(self.path)
        for i in range(6):
            self.led.append("task.create", src="caller", src_kind="client", dst=f"agent-{i % 2}", task_id=f"task_{i:012x}",
                            outcome="queued", req=f"request body number {i}")

    def tearDown(self):
        self.led.close()
        self.tmp.cleanup()

    def test_chain_is_unbroken_and_linked(self):
        res = self.led.verify()
        self.assertTrue(res["ok"])
        self.assertEqual((res["rows"], res["first_seq"], res["last_seq"]), (6, 1, 6))
        rows = raw(self.path).execute("SELECT seq,prev_hash,hash FROM flow_ledger ORDER BY seq").fetchall()
        self.assertEqual(rows[0]["prev_hash"], audit.GENESIS)
        for a, b in zip(rows, rows[1:]):
            self.assertEqual(b["prev_hash"], a["hash"])
        self.assertEqual(self.led.last_verify()["rows"], 6)

    def test_sql_update_and_delete_are_refused(self):
        c = raw(self.path)
        with self.assertRaises(sqlite3.IntegrityError):
            c.execute("UPDATE flow_ledger SET src='someone-else' WHERE seq=2")
        with self.assertRaises(sqlite3.IntegrityError):
            c.execute("DELETE FROM flow_ledger WHERE seq=2")
        with self.assertRaises(sqlite3.IntegrityError):
            c.execute("DELETE FROM flow_ledger")
        self.assertTrue(self.led.verify()["ok"])

    def test_verify_finds_a_changed_row(self):
        force(self.path, "UPDATE flow_ledger SET req_bytes=1 WHERE seq=3")
        res = verify_file(self.path)
        self.assertFalse(res["ok"])
        self.assertEqual(res["broken_at"], 3)
        self.assertIn("changed", res["reason"])

    def test_verify_finds_a_changed_row_even_with_its_hash_recomputed(self):
        c = raw(self.path)
        row = dict(c.execute(f"SELECT {','.join(audit.FIELDS)},prev_hash FROM flow_ledger WHERE seq=3").fetchone())
        row["src"] = "innocent"
        force(self.path, "UPDATE flow_ledger SET src='innocent', hash=? WHERE seq=3", (audit.row_hash(row["prev_hash"], row),))
        res = verify_file(self.path)
        self.assertFalse(res["ok"])
        self.assertEqual(res["broken_at"], 4)      # the next row no longer links to it

    def test_verify_finds_a_removed_row(self):
        force(self.path, "DELETE FROM flow_ledger WHERE seq=4")
        res = verify_file(self.path)
        self.assertFalse(res["ok"])
        self.assertEqual(res["broken_at"], 5)
        self.assertIn("missing", res["reason"])

    def test_verify_finds_a_removed_first_row(self):
        force(self.path, "DELETE FROM flow_ledger WHERE seq=1")
        res = verify_file(self.path)
        self.assertFalse(res["ok"])
        self.assertEqual(res["broken_at"], 2)

    def test_verify_finds_reordered_rows(self):
        c = raw(self.path)
        c.execute("DROP TRIGGER flow_no_update")
        c.execute("UPDATE flow_ledger SET seq=100 WHERE seq=2")
        c.execute("UPDATE flow_ledger SET seq=2 WHERE seq=3")
        c.execute("UPDATE flow_ledger SET seq=3 WHERE seq=100")
        c.close()
        res = verify_file(self.path)
        self.assertFalse(res["ok"])
        self.assertEqual(res["broken_at"], 2)

    def test_cut_off_tail_needs_a_witness(self):
        head = self.led.head()
        self.assertEqual(head["seq"], 6)
        force(self.path, "DELETE FROM flow_ledger WHERE seq>=5")
        self.assertTrue(verify_file(self.path)["ok"])       # the chain alone cannot see a missing end
        res = verify_file(self.path, [{"seq": head["seq"], "hash": head["hash"]}])
        self.assertFalse(res["ok"])
        self.assertEqual(res["witness"]["mismatch"], [6])

    def test_rebuilt_chain_needs_a_witness(self):
        head = self.led.head()
        c = raw(self.path)
        c.execute("DROP TRIGGER flow_no_update")
        prev = audit.GENESIS
        for r in c.execute(f"SELECT {','.join(audit.FIELDS)} FROM flow_ledger ORDER BY seq").fetchall():
            row = dict(r)
            if row["seq"] == 2:
                row["dst"] = "somewhere-else"
            h = audit.row_hash(prev, row)
            c.execute("UPDATE flow_ledger SET dst=?, prev_hash=?, hash=? WHERE seq=?", (row["dst"], prev, h, row["seq"]))
            prev = h
        c.close()
        self.assertTrue(verify_file(self.path)["ok"])       # a full rebuild is self-consistent...
        res = verify_file(self.path, [{"seq": head["seq"], "hash": head["hash"]}])
        self.assertFalse(res["ok"])                         # ...but not the chain the witness saw
        self.assertTrue(verify_file(self.path, [{"seq": 0, "hash": audit.GENESIS}])["ok"])

    def test_witness_that_matches_passes(self):
        mid = raw(self.path).execute("SELECT seq,hash FROM flow_ledger WHERE seq=3").fetchone()
        res = self.led.verify([{"seq": 3, "hash": mid["hash"]}, self.led.head()])
        self.assertTrue(res["ok"])
        self.assertEqual(res["witness"], {"checked": 2, "mismatch": []})

    def test_running_hub_notices_a_tail_changed_behind_its_back(self):
        force(self.path, "DELETE FROM flow_ledger WHERE seq=6")
        self.led.append("task.create", src="caller", src_kind="client", dst="agent-0", outcome="queued")
        kinds = [r["kind"] for r in raw(self.path).execute("SELECT kind FROM flow_ledger ORDER BY seq").fetchall()]
        self.assertEqual(kinds[-2:], ["audit.alarm", "task.create"])
        self.assertEqual(self.led.alarms, 1)
        self.assertTrue(verify_file(self.path)["ok"])

    def test_bodies_are_not_stored_only_size_and_hash(self):
        secret = "PROMPT-BODY-zx81-" * 20
        self.led.append("task.create", src="caller", src_kind="client", dst="agent-0", req=secret, res=secret + "RESULT")
        row = raw(self.path).execute("SELECT * FROM flow_ledger ORDER BY seq DESC LIMIT 1").fetchone()
        self.assertEqual(row["req_bytes"], len(secret))
        self.assertEqual(len(row["req_sha256"]), 64)
        self.assertEqual(row["res_bytes"], len(secret) + 6)
        self.led.close()
        blob = b"".join(p.read_bytes() for p in Path(self.tmp.name).iterdir())
        self.assertNotIn(b"PROMPT-BODY-zx81", blob)
        self.led = Ledger(self.path)

    def test_reopen_continues_the_chain(self):
        self.led.close()
        self.led = Ledger(self.path)
        self.led.append("task.create", src="caller", src_kind="client", dst="agent-1", outcome="queued")
        res = self.led.verify()
        self.assertTrue(res["ok"])
        self.assertEqual(res["rows"], 7)
        self.assertEqual(self.led.alarms, 0)

    def test_prune_leaves_an_anchor_and_a_row(self):
        self.led.close()          # start over with three old rows and three new ones
        self.path.unlink()
        self.led = Ledger(self.path)
        for i in range(3):
            self.led.append("task.create", src="caller", src_kind="client", dst="agent-0", ts="2020-01-01T00:00:00.000Z")
        for i in range(3):
            self.led.append("task.create", src="caller", src_kind="client", dst="agent-0")
        self.assertEqual(self.led.prune(10), 0)             # below the floor: nothing happens
        self.assertEqual(self.led.prune(30), 3)
        res = self.led.verify()
        self.assertTrue(res["ok"])
        self.assertEqual((res["anchor_seq"], res["first_seq"], res["rows"]), (3, 4, 4))
        kinds = [r["kind"] for r in raw(self.path).execute("SELECT kind FROM flow_ledger ORDER BY seq").fetchall()]
        self.assertEqual(kinds[-1], "audit.prune")
        with self.assertRaises(sqlite3.IntegrityError):     # what is left is still append-only
            raw(self.path).execute("DELETE FROM flow_ledger WHERE seq=5")

    def test_scheduled_prune_follows_the_setting_as_it_is_now(self):
        self.led.close()          # start over: the old rows must be the first ones
        self.path.unlink()
        self.led = Ledger(self.path)
        for i in range(3):
            self.led.append("task.create", src="caller", src_kind="client", dst="agent-0", ts="2020-01-01T00:00:00.000Z")
        self.led.set_settings({"retention_days": 30})
        self.led.set_settings({"retention_days": 0})        # switched off before the round gets to pruning
        self.assertEqual(self.led.prune(), 0)
        self.led.set_settings({"retention_days": 30})
        self.assertGreaterEqual(self.led.prune(), 3)
        self.assertTrue(self.led.verify()["ok"])

    def test_prune_never_drops_a_newer_row_behind_an_old_one(self):
        self.led.close()
        self.path.unlink()
        self.led = Ledger(self.path)
        old = "2020-01-01T00:00:00.000Z"
        for ts in (old, old, None, old, None):          # an old timestamp after a new one (clock went back)
            self.led.append("task.create", src="caller", src_kind="client", dst="agent-0", ts=ts)
        self.assertEqual(self.led.prune(30), 2)         # only the unbroken old run at the start
        res = self.led.verify()
        self.assertEqual((res["ok"], res["anchor_seq"], res["first_seq"]), (True, 2, 3))
        self.assertEqual(self.led.prune(30), 0)

    def test_append_never_raises(self):
        self.led._conn.close()
        self.assertIsNone(self.led.append("task.create", src="x", src_kind="client", dst="y"))
        self.assertEqual(self.led.errors, 1)
        self.led = Ledger(self.path)


class WriterTest(unittest.TestCase):
    """The hub's mode: rows go through one writer thread."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "audit.sqlite3"
        self.led = Ledger(self.path, background=True)

    def tearDown(self):
        self.led.close()
        self.tmp.cleanup()

    def test_rows_keep_their_order_and_bodies_are_measured(self):
        for i in range(300):
            self.led.append("task.create", src="c", src_kind="client", dst="a", req="body %d" % i, detail={"i": i})
        self.assertTrue(self.led.flush())
        rows = raw(self.path).execute("SELECT seq,detail,req_bytes,req_sha256 FROM flow_ledger ORDER BY seq").fetchall()
        self.assertEqual([r["detail"] for r in rows], ['{"i":%d}' % i for i in range(300)])
        self.assertEqual((rows[7]["req_bytes"], rows[7]["req_sha256"]), audit.measure("body 7"))
        self.assertEqual(self.led._pending_bytes, 0)
        self.assertTrue(self.led.verify()["ok"])

    def test_one_bad_row_does_not_take_the_batch_with_it(self):
        self.led._lock.acquire()            # hold the writer so the rows pile up into one batch
        try:
            for i in range(5):
                self.led.append("task.create", src="c", src_kind="client", dst="a", detail={"i": i})
            self.led._q.put({**{f: None for f in audit.FIELDS}, "ts": "t", "kind": None})      # violates NOT NULL
            for i in range(5, 10):
                self.led.append("task.create", src="c", src_kind="client", dst="a", detail={"i": i})
        finally:
            self.led._lock.release()
        self.assertFalse(self.led.flush())      # says so: a row handed over before it could not be written
        self.assertTrue(self.led.flush())
        res = self.led.verify()
        self.assertEqual((res["ok"], res["rows"], self.led.errors), (True, 10, 1))

    def test_huge_numbers_are_clamped_not_fatal(self):
        self.led.append("task.finish", src="c", src_kind="client", dst="a", req_tokens=10**30, res_tokens=-5, duration_ms=10**40)
        self.led.flush()
        row = raw(self.path).execute("SELECT req_tokens,res_tokens,duration_ms FROM flow_ledger").fetchone()
        self.assertEqual(tuple(row), (2**62, 0, 2**62))
        self.assertEqual(self.led.errors, 0)

    def test_flush_returns_under_steady_traffic(self):
        import threading
        stop = threading.Event()

        def pump():
            while not stop.is_set():
                self.led.append("task.create", src="c", src_kind="client", dst="a")

        t = threading.Thread(target=pump, daemon=True)
        t.start()
        try:
            t0 = time.time()
            self.assertTrue(self.led.flush(timeout=10))
            self.assertLess(time.time() - t0, 5)
        finally:
            stop.set()
            t.join()

    def test_settings_change_and_its_row_are_written_together(self):
        self.led._lock.acquire()
        try:
            self.led.append("task.create", src="c", src_kind="client", dst="a")
        finally:
            self.led._lock.release()
        self.led.set_settings({"flag_burst_count": 9})
        kinds = [r["kind"] for r in raw(self.path).execute("SELECT kind FROM flow_ledger ORDER BY seq").fetchall()]
        self.assertEqual(kinds, ["task.create", "settings.change"])     # no flush needed: it is already there

    def test_shutdown_writes_out_what_was_only_counted(self):
        ctx = audit.Ctx(cred="bad-key", remote="192.0.2.1", method="GET", path="/api/runs")
        for _ in range(5):
            self.led.refused(ctx, 401)
        self.led.note_read(audit.Ctx(cred="write-token", client="web-ui", path="/api/runs"), 1000)
        self.led.shutdown()
        rows = raw(self.path).execute("SELECT kind,detail,res_bytes FROM flow_ledger ORDER BY seq").fetchall()
        self.assertEqual(sorted((r["kind"], r["res_bytes"]) for r in rows), [("auth.denied", None), ("auth.denied", None), ("read.summary", 1000)])
        self.assertIn('"count":4', "".join(r["detail"] for r in rows))


    def test_settings_and_their_rows_are_all_or_nothing(self):
        real = self.led._write

        def broken(rows, meta=None):
            raise sqlite3.OperationalError("disk I/O error")
        self.led._write = broken
        with self.assertRaises(ValueError):
            self.led.set_settings({"flag_burst_count": 7, "flag_chain_depth": 3})
        self.led._write = real
        self.assertEqual(self.led.settings()["flag_burst_count"], DEFAULTS["flag_burst_count"])
        self.assertEqual(rows_of(self.path, "settings.change"), [])
        self.led.set_settings({"flag_burst_count": 7, "flag_chain_depth": 3})
        self.assertEqual(len(rows_of(self.path, "settings.change")), 2)
        self.assertEqual(Ledger(self.path).settings()["flag_burst_count"], 7)

    def test_flush_gives_up_after_its_deadline(self):
        live = self.led._q
        self.led._q = queue.Queue(maxsize=1)     # a writer that never comes: the line is full
        self.led._q.put("x")
        t0 = time.time()
        self.assertFalse(self.led.flush(timeout=0.3))
        self.assertLess(time.time() - t0, 2)
        self.led.flush = lambda timeout=0.2: Ledger.flush(self.led, 0.2)     # the callers' 30 s would only slow the test
        with self.assertRaises(ValueError):
            self.led.set_settings({"flag_burst_count": 9})
        self.assertTrue(self.led.verify()["behind"])
        self.led._q = live
        del self.led.flush
        self.assertTrue(self.led.flush())

    def test_close_writes_out_what_was_only_counted(self):
        led = Ledger(Path(self.tmp.name) / "other.sqlite3", background=True)
        led.note_read(Ctx(client="reader", cred="read-token"), 1234)
        led.close()
        r = rows_of(Path(self.tmp.name) / "other.sqlite3", "read.summary")
        self.assertEqual([x["res_bytes"] for x in r], [1234])

class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "audit.sqlite3"
        self.led = Ledger(self.path)

    def tearDown(self):
        self.led.close()
        self.tmp.cleanup()

    def kinds(self):
        return [(r["kind"], r["outcome"]) for r in raw(self.path).execute("SELECT kind,outcome FROM flow_ledger ORDER BY seq").fetchall()]

    def test_defaults_and_validation(self):
        self.assertEqual(self.led.settings(), audit.DEFAULTS)
        for bad in ({"nope": 1}, {"recording": 1}, {"flag_burst_count": "9"}, {"flag_burst_count": 1}, {"flag_night_end": 25},
                    {"retention_days": 5}, {"flag_chain_depth": True}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.led.set_settings(bad)
        self.assertEqual(self.kinds(), [])

    def test_change_is_recorded_and_survives_reopen(self):
        self.led.set_settings({"flag_burst_count": 7, "flag_chain_depth": audit.DEFAULTS["flag_chain_depth"]})
        self.assertEqual(self.kinds(), [("settings.change", "ok")])     # the unchanged key makes no row
        row = raw(self.path).execute("SELECT detail FROM flow_ledger").fetchone()
        self.assertIn('"key":"flag_burst_count"', row["detail"])
        self.assertIn('"new":7', row["detail"])
        self.led.close()
        self.led = Ledger(self.path)
        self.assertEqual(self.led.settings()["flag_burst_count"], 7)

    def test_recording_off_keeps_the_switch_and_refusals(self):
        self.led.set_settings({"recording": False})
        self.assertIsNone(self.led.append("task.create", src="a", src_kind="client", dst="b"))
        self.assertIsNotNone(self.led.append("auth.denied", src="unknown", src_kind="unknown", dst="hub", outcome="refused"))
        self.led.set_settings({"recording": True})
        self.assertIsNotNone(self.led.append("task.create", src="a", src_kind="client", dst="b"))
        self.assertEqual([k for k, _ in self.kinds()], ["settings.change", "auth.denied", "settings.change", "task.create"])
        self.assertTrue(self.led.verify()["ok"])


class HelpersTest(unittest.TestCase):
    def test_path_class_hides_ids_and_strangers_text(self):
        self.assertEqual(audit.path_class("/api/runs/run_0123456789ab/cancel"), "/api/runs/{id}/cancel")
        self.assertEqual(audit.path_class("/api/agents/some agent<script>/delete"), "/api/agents/{id}/delete")
        self.assertEqual(audit.path_class("/api/<img src=x onerror=alert(1)>"), "/(other)")
        self.assertEqual(audit.path_class("/wp-login.php"), "/(other)")
        self.assertEqual(audit.path_class("/api/tasks/claim"), "/api/tasks/claim")
        self.assertEqual(audit.path_class("/mcp"), "/mcp")

    def test_clean_strips_markup(self):
        self.assertEqual(audit.clean('<img src=x onerror="alert(1)">'), "img srcx onerroralert1")
        self.assertEqual(len(audit.clean("a" * 500)), 64)
        self.assertEqual(audit.clean("claude-a@host.local"), "claude-a@host.local")

    def test_usage_numbers_across_adapters(self):
        self.assertEqual(audit.usage_numbers({"total_cost_usd": 0.5, "usage": {"input_tokens": 10, "cache_read_input_tokens": 90,
                                                                              "cache_creation_input_tokens": 5, "output_tokens": 7}}),
                         (105, 7, 0.5))
        self.assertEqual(audit.usage_numbers({"input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 9}), (100, 9, None))
        self.assertEqual(audit.usage_numbers({"prompt_tokens": 3, "completion_tokens": 4, "total_cost_usd": 0.001}), (3, 4, 0.001))
        self.assertEqual(audit.usage_numbers(None), (None, None, None))
        self.assertEqual(audit.usage_numbers({"usage": "junk", "input_tokens": True}), (None, None, None))

    def test_classify_name(self):
        agents = {"claude-a": ("claude", "box")}
        self.assertEqual(audit.classify_name("web", agents)[:2], ("web-ui", "human-ui"))
        self.assertEqual(audit.classify_name("claude-a", agents)[:2], ("claude-a", "agent"))
        self.assertEqual(audit.classify_name("hubctl", agents)[1], "cli")
        self.assertEqual(audit.classify_name("", agents)[:2], ("unknown", "unknown"))
        self.assertEqual(audit.classify_name("some-script", agents)[1], "client")


class CostTest(unittest.TestCase):
    """Writing a row must stay cheap: it happens on the request path."""

    def test_append_is_fast(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = Ledger(Path(tmp) / "audit.sqlite3")
            body = "x" * 12000
            t0 = time.perf_counter()
            for i in range(500):
                led.append("task.create", src="caller", src_kind="client", dst="agent", req=body, detail={"i": i})
            per = (time.perf_counter() - t0) / 500
            self.assertTrue(led.verify()["ok"])
            led.close()
        self.assertLess(per, 0.005, f"{per * 1000:.2f} ms per row")


if __name__ == "__main__":
    unittest.main()
