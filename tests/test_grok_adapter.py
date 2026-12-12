"""grok adapter (xAI Grok Build CLI): flags, stream-json parsing, failures, and the remote allow-list.

A fake `grok` executable stands in for the real one: it records its argv and the prompt file's text,
then prints canned stream-json lines chosen by FAKE_GROK_MODE.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from agent_hub.adapters import (ADAPTERS, AdapterResult, grok_is_limit, grok_model_args, grok_permission_args,
                                grok_remote_refusal, run_grok)

FAKE_GROK = r'''#!%(python)s
import json, os, sys
argv = sys.argv[1:]
rec = {"argv": argv, "cwd": os.getcwd(), "git_config_global": os.environ.get("GIT_CONFIG_GLOBAL")}
if "--prompt-file" in argv:
    path = argv[argv.index("--prompt-file") + 1]
    rec["prompt_path"] = path
    rec["prompt"] = open(path, encoding="utf-8").read()
    rec["prompt_mode"] = oct(os.stat(path).st_mode & 0o777)
open(os.environ["FAKE_GROK_RECORD"], "w", encoding="utf-8").write(json.dumps(rec))
mode = os.environ.get("FAKE_GROK_MODE", "ok")
sid = "sess-1"
def out(ev):
    ev.setdefault("session_id", sid)
    print(json.dumps(ev, ensure_ascii=False), flush=True)
out({"type": "system", "subtype": "init", "apiKeySource": "login", "cwd": os.getcwd(), "model": "grok-4.7", "permissionMode": "default"})
out({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "..."}]}})
if mode == "noapproval":
    print("permission required: Execute `ls` was not run, as a headless run cannot ask for approval", file=sys.stderr)
    sys.exit(0)
if mode == "limit":
    out({"type": "retry", "attempt": 1, "error": "rate_limit", "delay_ms": 1000})
    out({"type": "result", "subtype": "error", "is_error": True, "result": "rate limit exceeded: usage limit reached for your plan"})
    sys.exit(0)
if mode == "crash":
    print("error: not signed in", file=sys.stderr)
    sys.exit(3)
out({"type": "thinking", "subtype": "delta", "text": "考え"})
out({"type": "thinking", "subtype": "delta", "text": "中"})
out({"type": "thinking", "subtype": "completed"})
out({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "まず書きます。"}]}})
out({"type": "tool_call", "subtype": "started", "call_id": "c0", "tool_call": {"function": {"name": "search_replace", "arguments": json.dumps({"file_path": "/w/hello.txt", "new_string": "hi"})}, "startedAtMs": "1"}})
out({"type": "tool_call", "subtype": "started", "call_id": "c1", "tool_call": {"shellToolCall": {"args": {"command": "ls -la"}}, "startedAtMs": "1"}})
out({"type": "tool_call", "subtype": "completed", "call_id": "c0", "tool_call": {"function": {"name": "search_replace", "arguments": "{}", "result": {"success": {"type": "SearchReplace"}}}, "startedAtMs": "1", "completedAtMs": "2"}})
out({"type": "tool_call", "subtype": "completed", "call_id": "c1", "tool_call": {"shellToolCall": {"args": {"command": "ls -la"}, "result": {"success": {"command": "ls -la", "stdout": "hello.txt\n"}}}, "startedAtMs": "1", "completedAtMs": "2"}})
out({"type": "tool_call", "subtype": "completed", "call_id": "c2", "tool_call": {"shellToolCall": {"args": {"command": "x"}, "result": {"spawnError": {"command": "x"}}}}})
print("this line is not json")
out({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "できた"}]}})
out({"type": "result", "subtype": "success", "duration_ms": 4902, "is_error": False, "result": "まず書きます。できた", "request_id": "r1",
     "usage": {"inputTokens": 8297, "outputTokens": 311, "cacheReadTokens": 28160, "reasoningTokens": 147}})
'''


class GrokArgsTest(unittest.TestCase):
    def test_model_args(self):
        self.assertEqual(grok_model_args({}), [])
        self.assertEqual(grok_model_args({"model": "grok-4.7"}), ["-m", "grok-4.7"])
        self.assertEqual(grok_model_args({"model": "grok-4.7@high"}), ["-m", "grok-4.7", "--reasoning-effort", "high"])
        self.assertEqual(grok_model_args({"model": "grok-4.7", "reasoning_effort": "low"}), ["-m", "grok-4.7", "--reasoning-effort", "low"])
        self.assertEqual(grok_model_args({"model": "grok-4.7@high", "reasoning_effort": "low"}), ["-m", "grok-4.7", "--reasoning-effort", "high"])

    def test_permission_defaults_are_approve_inside_strict_sandbox(self):
        self.assertEqual(grok_permission_args({}), ["--always-approve", "--sandbox", "strict"])

    def test_permission_overrides(self):
        self.assertEqual(grok_permission_args({"sandbox": "workspace"}), ["--always-approve", "--sandbox", "workspace"])
        self.assertEqual(grok_permission_args({"sandbox": "off"}), ["--always-approve"])
        self.assertEqual(grok_permission_args({"sandbox": False}), ["--always-approve"])
        self.assertEqual(grok_permission_args({"permission_mode": "plan"}), ["--permission-mode", "plan", "--sandbox", "strict"])
        self.assertEqual(grok_permission_args({"always_approve": False, "sandbox": "read-only"}), ["--sandbox", "read-only"])

    def test_limit_words(self):
        for text in ("subscription:free-usage-exhausted", "API rate limit", "Quota exceeded", "payment required",
                     "HTTP 429 Too Many Requests", "status 402", "You've hit your usage limit"):
            self.assertTrue(grok_is_limit(text), text)
        for text in ("", None, "file not found", "max-turns limit reached", "Image limit reached", "port 4290"):
            self.assertFalse(grok_is_limit(text), text)

    def test_registered(self):
        self.assertIs(ADAPTERS["grok"], run_grok)


class GrokRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bin = root / "grok"
        self.bin.write_text(FAKE_GROK % {"python": sys.executable}, encoding="utf-8")
        self.bin.chmod(self.bin.stat().st_mode | stat.S_IXUSR)
        self.record = root / "record.json"
        self.work = root / "work"
        self.work.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, prompt="hello", mode="ok", workdir="work", **cfg):
        cfg = {"name": "grok-test", "kind": "grok", "bin": str(self.bin),
               "env": {"FAKE_GROK_RECORD": str(self.record), "FAKE_GROK_MODE": mode, **cfg.pop("env", {})}, **cfg}
        res = AdapterResult()
        wd = str(self.work) if workdir == "work" else workdir
        msgs = list(run_grok(prompt, wd, cfg, res))
        rec = json.loads(self.record.read_text(encoding="utf-8")) if self.record.exists() else None
        return msgs, res, rec

    def test_default_command_line(self):
        msgs, res, rec = self._run(prompt="/slash で始まる\n-p も平気", model="grok-4.7@high")
        argv = rec["argv"]
        self.assertEqual(argv[0], "--prompt-file")
        self.assertEqual(argv[2:], ["--verbatim", "--output-format", "stream-json", "-m", "grok-4.7", "--reasoning-effort", "high",
                                    "--always-approve", "--sandbox", "strict", "--cwd", str(self.work), "--no-memory"])
        self.assertEqual(rec["prompt"], "/slash で始まる\n-p も平気")
        self.assertEqual(rec["prompt_mode"], "0o600")
        self.assertEqual(os.path.realpath(rec["cwd"]), os.path.realpath(str(self.work)))
        self.assertEqual(rec["git_config_global"], os.devnull)  # strict sandbox cannot read ~/.gitconfig
        self.assertFalse(os.path.exists(rec["prompt_path"]), "prompt file must be removed after the run")
        self.assertTrue(msgs[0]["content"].startswith("$ "))
        self.assertNotIn("/slash", msgs[0]["content"])  # the prompt itself is not in the command line

    def test_optional_flags(self):
        _, _, rec = self._run(sandbox="workspace", memory=True, max_turns=7, resume="sess-0", args=["--disable-web-search"])
        argv = rec["argv"][2:]
        self.assertEqual(argv, ["--verbatim", "--output-format", "stream-json", "--always-approve", "--sandbox", "workspace",
                                "--cwd", str(self.work), "--resume", "sess-0", "--max-turns", "7", "--disable-web-search"])
        self.assertEqual(rec["git_config_global"], os.environ.get("GIT_CONFIG_GLOBAL"))  # untouched outside strict

    def test_git_config_env_is_not_overridden(self):
        _, _, rec = self._run(env={"GIT_CONFIG_GLOBAL": "/etc/gitconfig"})
        self.assertEqual(rec["git_config_global"], "/etc/gitconfig")

    def test_stream_is_normalized(self):
        msgs, res, _ = self._run()
        roles = [m["role"] for m in msgs]
        self.assertEqual(roles, ["system", "system", "thinking", "assistant", "tool_use", "tool_use",
                                 "tool_result", "tool_result", "tool_result", "stderr", "assistant", "result"])
        self.assertEqual(msgs[1]["data"]["model"], "grok-4.7")
        self.assertEqual(msgs[2]["content"], "考え中")
        self.assertEqual(msgs[4]["content"], "search_replace: /w/hello.txt")
        self.assertEqual(msgs[4]["data"]["id"], "c0")
        self.assertEqual(msgs[5]["content"], "Bash: ls -la")
        self.assertFalse(msgs[6]["data"]["is_error"])
        self.assertEqual(msgs[7]["content"], "hello.txt\n")
        self.assertTrue(msgs[8]["data"]["is_error"])
        self.assertEqual(msgs[9]["content"], "this line is not json")
        # the CLI's `result` glues all assistant text; the hub's final answer is the last message only
        self.assertEqual(res.final, "できた")
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.session_id, "sess-1")
        self.assertEqual(res.usage["usage"]["inputTokens"], 8297)
        self.assertEqual(res.usage["billing"], "subscription")
        self.assertNotIn("total_cost_usd", res.usage)
        self.assertEqual(msgs[-1]["content"], "")

    def test_limit_is_a_failure_with_a_mark(self):
        msgs, res, _ = self._run(mode="limit")
        self.assertEqual(res.final, "")
        self.assertEqual(res.exit_code, 1)  # the CLI exits 0 even then; the runner must see a failure
        self.assertTrue(res.usage.get("limit"))
        self.assertIn("上限", res.error)
        self.assertIn("usage limit", res.error)
        retry = [m for m in msgs if m["data"].get("retry")]
        self.assertEqual(len(retry), 1)
        self.assertTrue(retry[0]["data"]["limit"])
        self.assertIn("usage limit", [m for m in msgs if m["role"] == "stderr"][-1]["content"])

    def test_refused_tool_without_approval_has_no_answer(self):
        msgs, res, _ = self._run(mode="noapproval", always_approve=False)
        self.assertEqual(res.final, "")
        self.assertIn("cannot ask for approval", msgs[-1]["content"])

    def test_crash_exit_code_and_stderr(self):
        msgs, res, _ = self._run(mode="crash")
        self.assertEqual(res.exit_code, 3)
        self.assertEqual(res.final, "")
        self.assertEqual(msgs[-1]["role"], "stderr")
        self.assertIn("not signed in", msgs[-1]["content"])


class GrokCancelTest(unittest.TestCase):
    """The runner cancels with res.proc.kill(). Under a sandbox the Popen is only a launcher (bwrap) and
    the agent is a re-parented grandchild, so the kill must reach the whole process group."""

    def test_kill_reaches_a_reparented_grandchild(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pidfile = root / "agent.pid"
            fake = root / "grok"
            # launcher: starts the "agent" in the background (same process group, inherits stdout) and waits
            fake.write_text(f"""#!/bin/sh
( echo $$ > /dev/null; sh -c 'echo $$ > {pidfile}; echo "{{\\"type\\":\\"system\\",\\"subtype\\":\\"init\\",\\"session_id\\":\\"s\\",\\"model\\":\\"m\\"}}"; exec sleep 60' ) &
wait
""", encoding="utf-8")
            fake.chmod(0o755)
            res = AdapterResult()
            gen = run_grok("x", str(root), {"bin": str(fake), "kill_grace": 1}, res)
            started = time.time()
            roles = []
            for m in gen:
                roles.append(m["role"])
                if len(roles) == 2:  # "$ cmd" and the init line: the agent is up
                    agent = int(pidfile.read_text())
                    os.kill(res.proc.pid, 9)  # what Popen.kill() did: only the launcher dies
                    time.sleep(0.3)
                    os.kill(agent, 0)  # ... and the agent is still alive (raises if not)
                    res.proc.kill()
            self.assertLess(time.time() - started, 20, "the stream must end when the group is killed")
            time.sleep(0.2)
            with self.assertRaises(ProcessLookupError):
                os.kill(agent, 0)
            self.assertEqual(res.final, "")


class GrokRemoteGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _repo(self, name, *remotes):
        d = self.root / name
        d.mkdir()
        subprocess.run(["git", "init", "-q", str(d)], check=True)
        for i, url in enumerate(remotes):
            subprocess.run(["git", "-C", str(d), "remote", "add", f"r{i}", url], check=True)
        return str(d)

    def test_plain_folder_and_repo_without_remote_pass(self):
        plain = self.root / "plain"
        plain.mkdir()
        self.assertEqual(grok_remote_refusal(str(plain), {}), "")
        self.assertEqual(grok_remote_refusal(self._repo("local"), {}), "")

    def test_repo_with_remote_is_refused_by_default(self):
        d = self._repo("corp", "https://github.com/some-company/secret.git")
        msg = grok_remote_refusal(d, {})
        self.assertIn("some-company/secret", msg)
        self.assertIn("allow_remotes", msg)

    def test_subfolder_of_a_repo_is_refused_too(self):
        d = self._repo("corp", "git@github.com:some-company/secret.git")
        sub = Path(d) / "src"
        sub.mkdir()
        self.assertNotEqual(grok_remote_refusal(str(sub), {}), "")

    def test_allow_list(self):
        d = self._repo("mine", "https://github.com/me/tool.git")
        allow = {"allow_remotes": [r"github\.com[:/]me/"]}
        self.assertEqual(grok_remote_refusal(d, allow), "")
        self.assertEqual(grok_remote_refusal(d, {"allow_remotes": r"github\.com[:/]me/"}), "")
        self.assertNotEqual(grok_remote_refusal(d, {"allow_remotes": [r"github\.com[:/]other/"]}), "")
        self.assertEqual(grok_remote_refusal(d, {"allow_remotes": ["*"]}), "")

    def test_home_and_above_are_refused(self):
        home = os.path.expanduser("~")
        for d in (home, os.path.dirname(home), "/"):
            self.assertIn("ホーム", grok_remote_refusal(d, {}), d)
            self.assertIn("ホーム", grok_remote_refusal(d, {"allow_remotes": ["github"]}), d)
            self.assertEqual(grok_remote_refusal(d, {"allow_remotes": ["*"]}), "")

    def test_every_remote_must_match(self):
        d = self._repo("mixed", "https://github.com/me/tool.git", "https://github.com/some-company/tool.git")
        self.assertIn("some-company", grok_remote_refusal(d, {"allow_remotes": [r"github\.com[:/]me/"]}))

    def test_refused_run_never_starts_the_cli(self):
        d = self._repo("corp", "https://github.com/some-company/secret.git")
        marker = self.root / "started"
        fake = self.root / "grok"
        fake.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
        fake.chmod(0o755)
        res = AdapterResult()
        msgs = list(run_grok("secret prompt", d, {"bin": str(fake)}, res))
        self.assertFalse(marker.exists())
        self.assertEqual([m["role"] for m in msgs], ["stderr"])
        self.assertEqual(res.exit_code, 2)
        self.assertEqual(res.final, "")
        self.assertIsNone(res.proc)
        self.assertIn("allow_remotes", res.error)  # the runner reports this instead of "exit code 2"


if __name__ == "__main__":
    unittest.main()
