"""Minimal stdio MCP server exposing the hub to an orchestrating Claude Code session."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from typing import Any, Callable

from .client import HubClient
from . import league
from .util import load_dotenv, truncate

INSTRUCTIONS = (
    "agent-hub lets you delegate work to other AI agents (Claude on other accounts/machines, Codex/GPT-6 Astra, Kimi, Grok) "
    "and run cross-vendor review panels. Use list_agents to see who is online, dispatch for a single job, "
    "review_panel to have several agents solve + review each other + synthesize. Results are stored on the hub "
    "and visible in the web UI; always report the run URL to the user."
)


_local = threading.local()  # per-thread HubClient override (the hub's own HTTP transport injects one)


def _client() -> HubClient:
    c = getattr(_local, "client", None)
    if c is not None:
        return c
    load_dotenv()
    return HubClient()


def _url(path: str) -> str:
    return (os.environ.get("HUB_PUBLIC_URL") or os.environ.get("HUB_URL") or "http://127.0.0.1:8765").rstrip("/") + path


def _wait_run(c: HubClient, run_id: str, timeout: float) -> dict[str, Any]:
    deadline = time.time() + timeout
    while True:
        run = c.get(f"/api/runs/{run_id}")["run"]
        if run["status"] != "running" or time.time() >= deadline:
            return run
        time.sleep(min(5.0, max(0.05, deadline - time.time())))


def _run_summary(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": run["id"], "status": run["status"], "recipe": run["recipe"], "title": run["title"],
        "phase": run.get("state", {}).get("phase"), "url": _url(f"/runs/{run['id']}"),
        "tasks": [{"id": t["id"], "step": t["step"], "agent": t["agent"], "status": t["status"],
                   "error": t.get("error")} for t in run.get("tasks", [])],
        "summary": truncate(run.get("summary") or "", 20000),
    }


def t_list_agents(a: dict[str, Any]) -> Any:
    agents = _client().get("/api/agents")["agents"]
    return [{"name": x["name"], "kind": x["kind"], "host": x["host"], "status": x["status"], "online": x["online"]}
            for x in agents if x["online"] or a.get("include_offline")]


def t_dispatch(a: dict[str, Any]) -> Any:
    c = _client()
    run = c.post("/api/runs", {"recipe": "single", "project": a.get("project", "default"), "title": a.get("title") or a["prompt"][:60],
                               "created_by": "claude-code-mcp",
                               "spec": {"prompt": a["prompt"], "agent": a["agent"], "workdir": a.get("workdir"),
                                        "models": {a["agent"]: a["model"]} if a.get("model") else {}}})["run"]
    if a.get("wait", True):
        run = _wait_run(c, run["id"], float(a.get("timeout", 1800)))
        run = c.get(f"/api/runs/{run['id']}")["run"]
    return _run_summary(run)


def t_review_panel(a: dict[str, Any]) -> Any:
    c = _client()
    spec = {"prompt": a["prompt"], "solvers": a["solvers"], "reviewers": a.get("reviewers"),
            "synthesizer": a.get("synthesizer"), "workdir": a.get("workdir"), "models": a.get("models") or {},
            "angles": a.get("angles") or {}, "auto_angles": a.get("auto_angles", True), "planner": a.get("planner")}
    run = c.post("/api/runs", {"recipe": "review_panel", "project": a.get("project", "default"),
                               "title": a.get("title") or a["prompt"][:60], "created_by": "claude-code-mcp", "spec": spec})["run"]
    if a.get("wait", True):
        run = _wait_run(c, run["id"], float(a.get("timeout", 3600)))
    return _run_summary(c.get(f"/api/runs/{run['id']}")["run"])


def t_team(a: dict[str, Any]) -> Any:
    c = _client()
    spec = {"prompt": a["prompt"], "members": a["members"], "integrator": a.get("integrator"),
            "reviewers": a.get("reviewers"), "workdir": a.get("workdir"), "models": a.get("models") or {}}
    run = c.post("/api/runs", {"recipe": "team", "project": a.get("project", "default"),
                               "title": a.get("title") or a["prompt"][:60], "created_by": "claude-code-mcp", "spec": spec})["run"]
    if a.get("wait", True):
        run = _wait_run(c, run["id"], float(a.get("timeout", 3600)))
    return _run_summary(c.get(f"/api/runs/{run['id']}")["run"])


def t_parallel(a: dict[str, Any]) -> Any:
    c = _client()
    run = c.post("/api/runs", {"recipe": "parallel", "project": a.get("project", "default"),
                               "title": a.get("title") or a["prompt"][:60], "created_by": "claude-code-mcp",
                               "spec": {"prompt": a["prompt"], "agents": a["agents"], "workdir": a.get("workdir")}})["run"]
    if a.get("wait", True):
        run = _wait_run(c, run["id"], float(a.get("timeout", 1800)))
    return _run_summary(c.get(f"/api/runs/{run['id']}")["run"])


def t_get_run(a: dict[str, Any]) -> Any:
    c = _client()
    run = c.get(f"/api/runs/{a['run_id']}")["run"]
    out = _run_summary(run)
    if a.get("include_results"):
        out["results"] = {f"{t['step']}/{t['agent']}": truncate(t.get("result") or t.get("error") or "", 12000) for t in run["tasks"]}
    return out


def t_wait_run(a: dict[str, Any]) -> Any:
    c = _client()
    run = _wait_run(c, a["run_id"], float(a.get("timeout", 1800)))
    return _run_summary(c.get(f"/api/runs/{run['id']}")["run"])


def t_get_task_transcript(a: dict[str, Any]) -> Any:
    task = _client().get(f"/api/tasks/{a['task_id']}")["task"]
    msgs = task.pop("messages", [])
    lines = [f"[{m['role']}] {truncate(m['content'], 1500)}" for m in msgs if m["role"] in a.get("roles", ["assistant", "tool_use", "result", "stderr"])]
    return {"task": {k: task[k] for k in ("id", "agent", "step", "status", "error")}, "transcript": "\n".join(lines)[-40000:]}


def t_list_runs(a: dict[str, Any]) -> Any:
    runs = _client().get(f"/api/runs?limit={a.get('limit', 20)}" + (f"&project={a['project']}" if a.get("project") else ""))["runs"]
    return [{"id": r["id"], "title": r["title"], "recipe": r["recipe"], "status": r["status"], "created_at": r["created_at"], "url": _url(f"/runs/{r['id']}")} for r in runs]


def t_recommend_agents(a: dict[str, Any]) -> Any:
    return _client().post("/api/recommend", {"prompt": a.get("prompt", ""), "category": a.get("category"), "k": a.get("k", 3)})["recommend"]


def t_leaderboard(a: dict[str, Any]) -> Any:
    return _client().get("/api/leaderboard")["leaderboard"]


def t_submit_result(a: dict[str, Any]) -> Any:
    """Settle a running task of a webhook agent. Limited to that kind: POST /mcp is reachable from the internet,
    and its token must not be able to forge the answers of the other agents."""
    c = _client()
    result, error = (a.get("result") or "").strip(), (a.get("error") or "").strip()
    if not result and not error:
        raise ValueError("result or error is required")
    task = c.get(f"/api/tasks/{a['task_id']}")["task"]
    kinds = {x["name"]: x["kind"] for x in c.get("/api/agents")["agents"]}
    if kinds.get(task["agent"]) != "webhook":
        raise ValueError(f"task {task['id']} does not belong to a webhook agent")
    if task["status"] != "running":
        raise ValueError(f"task {task['id']} is already {task['status']}; the answer was not recorded")
    c.post("/api/messages", {"items": [{"task_id": task["id"], "actor": task["agent"],
                                        "role": "assistant" if result else "stderr", "content": result or error, "data": {}}]})
    done = c.post(f"/api/tasks/{task['id']}/finish", {"status": "done" if result else "failed", "result": result or None,
                                                      "error": None if result else error, "meta": {"kind": "webhook"}})["task"]
    return {"task_id": done["id"], "recorded": done["status"]}


AGENT_ARR = {"type": "array", "items": {"type": "string"}}
TOOLS: list[tuple[str, str, dict[str, Any], Callable[[dict[str, Any]], Any]]] = [
    ("list_agents", "List agents currently online on the hub (name, kind, host).",
     {"type": "object", "properties": {"include_offline": {"type": "boolean"}}}, t_list_agents),
    ("dispatch", "Send one prompt to one agent and (by default) wait for its final answer.",
     {"type": "object", "required": ["agent", "prompt"], "properties": {
         "agent": {"type": "string"}, "prompt": {"type": "string"}, "workdir": {"type": "string", "description": "absolute path on the runner machine"},
         "model": {"type": "string", "description": "model override for this job. claude: opus / fable / sonnet; codex: gpt-6-astra, gpt-6-astra@ultra (model@reasoning_effort), gpt-5.6-sol; grok (Grok Build): grok-4.7, grok-4.7@high"},
         "project": {"type": "string"}, "title": {"type": "string"}, "wait": {"type": "boolean"}, "timeout": {"type": "number"}}}, t_dispatch),
    ("review_panel", "Cross-vendor review: each solver answers independently, reviewers critique each other, synthesizer merges. Returns the synthesized result.",
     {"type": "object", "required": ["prompt", "solvers"], "properties": {
         "prompt": {"type": "string"}, "solvers": AGENT_ARR, "reviewers": AGENT_ARR, "synthesizer": {"type": "string"},
         "models": {"type": "object", "description": "per-agent model override, e.g. {\"claude-aspa1\": \"fable\", \"codex-aspa1\": \"gpt-6-astra@ultra\"}", "additionalProperties": {"type": "string"}},
         "angles": {"type": "object", "description": "per-solver assigned viewpoint/focus text so agents divide the problem instead of duplicating work", "additionalProperties": {"type": "string"}},
         "auto_angles": {"type": "boolean", "description": "default true: a planner agent assigns angles from agent profiles (traits + leaderboard) before solving"},
         "planner": {"type": "string", "description": "agent that assigns angles (default: synthesizer)"},
         "workdir": {"type": "string"}, "project": {"type": "string"}, "title": {"type": "string"},
         "wait": {"type": "boolean"}, "timeout": {"type": "number"}}}, t_review_panel),
    ("team", "Cooperative division of labor: a leader splits the job into per-member assignments, members work in parallel, integrator merges, everyone reviews, integrator finalizes. DEFAULT for building things together.",
     {"type": "object", "required": ["prompt", "members"], "properties": {
         "prompt": {"type": "string"}, "members": AGENT_ARR, "integrator": {"type": "string"}, "reviewers": AGENT_ARR,
         "models": {"type": "object", "description": "per-agent model override, e.g. {\"codex-aspa1\": \"gpt-6-astra@ultra\"}", "additionalProperties": {"type": "string"}}, "workdir": {"type": "string"},
         "project": {"type": "string"}, "title": {"type": "string"}, "wait": {"type": "boolean"}, "timeout": {"type": "number"}}}, t_team),
    ("parallel", "Same prompt to several agents at once; answers are then anonymously cross-scored (no synthesis).",
     {"type": "object", "required": ["prompt", "agents"], "properties": {
         "prompt": {"type": "string"}, "agents": AGENT_ARR, "workdir": {"type": "string"}, "project": {"type": "string"},
         "title": {"type": "string"}, "wait": {"type": "boolean"}, "timeout": {"type": "number"}}}, t_parallel),
    ("get_run", "Get status/summary of a run; include_results adds every task's final text.",
     {"type": "object", "required": ["run_id"], "properties": {"run_id": {"type": "string"}, "include_results": {"type": "boolean"}}}, t_get_run),
    ("wait_run", "Block until a run finishes (or timeout seconds).",
     {"type": "object", "required": ["run_id"], "properties": {"run_id": {"type": "string"}, "timeout": {"type": "number"}}}, t_wait_run),
    ("get_task_transcript", "Read the transcript (assistant text, tool calls, result) of one task.",
     {"type": "object", "required": ["task_id"], "properties": {"task_id": {"type": "string"}, "roles": AGENT_ARR}}, t_get_task_transcript),
    ("recommend_agents", "Casting: pick the best solvers + synthesizer for a prompt from the anonymous-review leaderboard (vendor-diverse). Use before review_panel.",
     {"type": "object", "properties": {"prompt": {"type": "string"}, "category": {"type": "string", "enum": league.CATEGORIES}, "k": {"type": "integer"}}}, t_recommend_agents),
    ("leaderboard", "Per-agent, per-category scores from anonymous reviews (avg score, times judged best, times adopted).",
     {"type": "object", "properties": {}}, t_leaderboard),
    ("submit_result", "For webhook agents only: return the final answer of a task you received by webhook. Call once with task_id and result (or error).",
     {"type": "object", "required": ["task_id"], "properties": {
         "task_id": {"type": "string"}, "result": {"type": "string", "description": "the complete final answer"},
         "error": {"type": "string", "description": "why the task could not be done (instead of result)"}}}, t_submit_result),
    ("list_runs", "List recent runs.", {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer"}}}, t_list_runs),
]


BY_NAME = {t[0]: t for t in TOOLS}
WAITING_TOOLS = ("dispatch", "review_panel", "team", "parallel", "wait_run")
RUNNING_HINT = "まだ実行中。続きは wait_run(run_id) か get_run(run_id, include_results=true) で取る"


def handle(req: dict[str, Any], max_wait: float | None = None, client: HubClient | None = None) -> dict[str, Any] | None:
    """Process one JSON-RPC message and return the response (None for notifications).

    max_wait caps the blocking tools' `timeout` — the HTTP transport uses it because a remote client
    (Grok など) gives up on a tool call long before the stdio default of 30 minutes. A capped run comes
    back with status "running" plus a hint to poll it.
    client, when given, replaces the env-configured HubClient for this call (the hub calls itself).
    """
    rid, method, params = req.get("id"), req.get("method"), req.get("params") or {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "agent-hub", "version": "0.1.0"}, "instructions": INSTRUCTIONS}}
    if rid is None:  # notifications (notifications/initialized, notifications/cancelled, ...) have no response
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": [{"name": n, "description": d, "inputSchema": s} for n, d, s, _ in TOOLS]}}
    if method == "tools/call":
        name = params.get("name")
        if name not in BY_NAME:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unknown tool {name}"}}
        args = dict(params.get("arguments") or {})
        if max_wait is not None and name in WAITING_TOOLS:
            try:
                args["timeout"] = min(float(args.get("timeout") or max_wait), max_wait)
            except (TypeError, ValueError):
                args["timeout"] = max_wait
        if client is not None:
            _local.client = client
        try:
            out = BY_NAME[name][3](args)
            if max_wait is not None and isinstance(out, dict) and out.get("status") == "running":
                out["hint"] = RUNNING_HINT
            return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=1)}]}}
        except Exception as e:  # noqa: BLE001
            return {"jsonrpc": "2.0", "id": rid, "result": {"isError": True, "content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}]}}
        finally:
            if client is not None:
                _local.client = None
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unknown method {method}"}}


def _send(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        res = handle(req)
        if res is not None:
            _send(res)


if __name__ == "__main__":
    main()
