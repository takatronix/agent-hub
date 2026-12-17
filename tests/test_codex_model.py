"""codex adapter: --model / reasoning-effort flags and default-model detection (gpt-6-astra etc.)."""
import tempfile
import unittest
from pathlib import Path

from agent_hub.adapters import codex_default_model, codex_model_args, default_model
from agent_hub.runner import AgentWorker


class CodexModelArgsTest(unittest.TestCase):
    def test_no_model_no_flags(self):
        self.assertEqual(codex_model_args({}), [])
        self.assertEqual(codex_model_args({"model": "", "reasoning_effort": None}), [])

    def test_model_only(self):
        self.assertEqual(codex_model_args({"model": "gpt-6-astra"}), ["--model", "gpt-6-astra"])

    def test_effort_suffix_in_model_string(self):
        self.assertEqual(codex_model_args({"model": "gpt-6-astra@ultra"}),
                         ["--model", "gpt-6-astra", "-c", 'model_reasoning_effort="ultra"'])

    def test_reasoning_effort_key(self):
        self.assertEqual(codex_model_args({"model": "gpt-6-astra", "reasoning_effort": "xhigh"}),
                         ["--model", "gpt-6-astra", "-c", 'model_reasoning_effort="xhigh"'])

    def test_suffix_beats_key(self):
        self.assertEqual(codex_model_args({"model": "gpt-6-astra@ultra", "reasoning_effort": "low"}),
                         ["--model", "gpt-6-astra", "-c", 'model_reasoning_effort="ultra"'])

    def test_effort_without_model(self):
        self.assertEqual(codex_model_args({"reasoning_effort": "high"}), ["-c", 'model_reasoning_effort="high"'])

    def test_task_override_replaces_agent_model(self):
        # runner does cfg = {**agent_cfg, "model": task.meta.model}
        agent_cfg = {"kind": "codex", "model": "gpt-5.6-sol", "reasoning_effort": "xhigh"}
        cfg = {**agent_cfg, "model": "gpt-6-astra@ultra"}
        self.assertEqual(codex_model_args(cfg), ["--model", "gpt-6-astra", "-c", 'model_reasoning_effort="ultra"'])


class CodexDefaultModelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _cfg(self):
        return {"kind": "codex", "env": {"CODEX_HOME": str(self.home)}}

    def test_model_and_effort_from_top_level_only(self):
        (self.home / "config.toml").write_text(
            'model = "gpt-6-astra"\nmodel_reasoning_effort = "ultra"\n\n[profiles.fast]\nmodel = "gpt-5.5"\n', encoding="utf-8")
        self.assertEqual(codex_default_model(self._cfg()), "gpt-6-astra@ultra")
        self.assertEqual(default_model("codex", self._cfg()), "gpt-6-astra@ultra")

    def test_model_without_effort(self):
        (self.home / "config.toml").write_text('personality = "pragmatic"\nmodel = "gpt-5.6-sol"\n', encoding="utf-8")
        self.assertEqual(codex_default_model(self._cfg()), "gpt-5.6-sol")

    def test_missing_config_is_empty(self):
        self.assertEqual(codex_default_model(self._cfg()), "")
        self.assertEqual(default_model("claude", {}), "")

    def test_runner_heartbeat_reports_detected_default(self):
        (self.home / "config.toml").write_text('model = "gpt-6-astra"\nmodel_reasoning_effort = "ultra"\n', encoding="utf-8")
        posts = []

        class FakeClient:
            def post(self, path, body):
                posts.append((path, body))
                return {}

        w = AgentWorker(FakeClient(), "h", {"name": "codex-h", **self._cfg()}, 1.0, None)
        w.heartbeat("idle")
        self.assertEqual(posts[0][1]["meta"], {"model": "gpt-6-astra@ultra", "model_source": "cli-config"})
        # explicit model wins and is reported as-is (plus effort key)
        w2 = AgentWorker(FakeClient(), "h", {"name": "codex-h2", "model": "gpt-6-astra", "reasoning_effort": "ultra", **self._cfg()}, 1.0, None)
        self.assertEqual(w2.heartbeat_meta(), {"model": "gpt-6-astra", "reasoning_effort": "ultra"})


if __name__ == "__main__":
    unittest.main()
