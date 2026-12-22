"""hubctl: small CLI for humans."""
from __future__ import annotations

import argparse
import json
import sys
import time

from .client import HubClient
from .util import load_dotenv


def main(argv: list[str] | None = None) -> None:
    load_dotenv()
    ap = argparse.ArgumentParser(prog="hubctl")
    ap.add_argument("--hub", help="hub url (default $HUB_URL)")
    ap.add_argument("--token", help="token (default $HUB_TOKEN)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("agents")
    sub.add_parser("runs").add_argument("--project")
    p = sub.add_parser("audit", help="flow ledger: head / verify / summary (through the hub; bin/hub-audit reads the file itself)")
    p.add_argument("what", choices=["head", "verify", "summary"]); p.add_argument("--period", default="24h")
    p.add_argument("--witness", help="verify: file of heads saved earlier (one JSON {seq,hash} per line)")
    p.add_argument("--save", help="head: append the head to this file (keep it on another machine)")
    p = sub.add_parser("run"); p.add_argument("run_id"); p.add_argument("--results", action="store_true")
    p = sub.add_parser("dispatch"); p.add_argument("agent"); p.add_argument("prompt"); p.add_argument("--workdir"); p.add_argument("--project", default="default"); p.add_argument("--no-wait", action="store_true")
    p = sub.add_parser("panel", help="review_panel"); p.add_argument("prompt"); p.add_argument("--solvers", required=True, help="comma separated"); p.add_argument("--reviewers"); p.add_argument("--synthesizer"); p.add_argument("--workdir"); p.add_argument("--project", default="default"); p.add_argument("--title"); p.add_argument("--no-wait", action="store_true")
    p = sub.add_parser("parallel"); p.add_argument("prompt"); p.add_argument("--agents", required=True); p.add_argument("--workdir"); p.add_argument("--project", default="default"); p.add_argument("--no-wait", action="store_true")
    p = sub.add_parser("cancel"); p.add_argument("run_id")
    p = sub.add_parser("transcript"); p.add_argument("task_id")
    sub.add_parser("oauth-code", help="/mcp の OAuth の同意ページに打つ合言葉を出す（5 分・1 回きり）")
    sub.add_parser("oauth-list", help="OAuth でつないだ客の一覧")
    p = sub.add_parser("oauth-revoke", help="OAuth のつながりを切る"); p.add_argument("grant_id", help="oauth-list の id、または all")
    a = ap.parse_args(argv)
    c = HubClient(a.hub, a.token)
    if a.cmd.startswith("oauth-"):
        try:
            c.get("/api/oauth/grants")
        except RuntimeError as e:
            if "hub 404" in str(e):
                sys.exit("この Hub の OAuth はオフ（Hub の .env に HUB_MCP_OAUTH_URL を書いて再起動するとオン）")
            raise

    def show(v):
        print(json.dumps(v, ensure_ascii=False, indent=1))

    def wait(run):
        print(f"run {run['id']} -> {c.url}/runs/{run['id']}", file=sys.stderr)
        if getattr(a, "no_wait", False):
            return run
        while run["status"] == "running":
            time.sleep(3)
            run = c.get(f"/api/runs/{run['id']}")["run"]
            busy = [f"{t['step']}/{t['agent']}:{t['status']}" for t in run["tasks"] if t["status"] != "done"]
            print(f"  [{run['state'].get('phase')}] {' '.join(busy)}", file=sys.stderr)
        print(f"== {run['status']} ==", file=sys.stderr)
        print(run["summary"])
        return run

    if a.cmd == "agents":
        for x in c.get("/api/agents")["agents"]:
            print(f"{'●' if x['online'] else '○'} {x['name']:<16} {x['kind']:<8} {x['host']:<12} {x['status']}")
    elif a.cmd == "audit":
        if a.what == "head":
            head = c.get("/api/audit/head")
            line = json.dumps({k: head[k] for k in ("seq", "hash", "rows", "at")})
            if a.save:
                with open(a.save, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            print(line)
        elif a.what == "verify":
            witness = None
            if a.witness:
                witness = []
                with open(a.witness, encoding="utf-8") as f:
                    for ln in f:
                        try:
                            witness.append(json.loads(ln))
                        except json.JSONDecodeError:
                            pass
            v = c.post("/api/audit/verify", {"witness": witness} if witness is not None else {})["verify"]
            show(v)
            print(f"OK: {v['rows']} rows, the chain is unbroken" if v["ok"] else f"BROKEN at seq {v['broken_at']}: {v['reason']}", file=sys.stderr)
            if not v["ok"]:
                sys.exit(1)
        else:
            s = c.get(f"/api/audit/summary?period={a.period}")
            show({k: s[k] for k in ("period", "from", "to", "recording", "totals", "flags")})
            for e in s["edges"]:
                print(f"{e['src']:<24} -> {e['dst']:<20} calls {e['calls']:<5} out {e['req_bytes']:<10} back {e['res_bytes']:<10} "
                      f"failed {e['failed']} refused {e['refused']}")
    elif a.cmd == "runs":
        for r in c.get("/api/runs" + (f"?project={a.project}" if a.project else ""))["runs"]:
            print(f"{r['id']}  {r['status']:<9} {r['recipe']:<13} {r['created_at'][:19]}  {r['title'][:60]}")
    elif a.cmd == "run":
        run = c.get(f"/api/runs/{a.run_id}")["run"]
        if a.results:
            for t in run["tasks"]:
                print(f"\n##### {t['step']} / {t['agent']} [{t['status']}]\n{t.get('result') or t.get('error') or ''}")
        else:
            show({k: run[k] for k in ("id", "title", "recipe", "status", "state", "created_at")}); print(run["summary"])
    elif a.cmd == "dispatch":
        wait(c.post("/api/runs", {"recipe": "single", "project": a.project, "title": a.prompt[:60], "created_by": "hubctl",
                                  "spec": {"prompt": a.prompt, "agent": a.agent, "workdir": a.workdir}})["run"])
    elif a.cmd == "panel":
        spec = {"prompt": a.prompt, "solvers": a.solvers.split(","), "workdir": a.workdir,
                "reviewers": a.reviewers.split(",") if a.reviewers else None, "synthesizer": a.synthesizer}
        wait(c.post("/api/runs", {"recipe": "review_panel", "project": a.project, "title": a.title or a.prompt[:60], "created_by": "hubctl", "spec": spec})["run"])
    elif a.cmd == "parallel":
        wait(c.post("/api/runs", {"recipe": "parallel", "project": a.project, "title": a.prompt[:60], "created_by": "hubctl",
                                  "spec": {"prompt": a.prompt, "agents": a.agents.split(","), "workdir": a.workdir}})["run"])
    elif a.cmd == "cancel":
        show(c.post(f"/api/runs/{a.run_id}/cancel", {}))
    elif a.cmd == "oauth-code":
        r = c.post("/api/oauth/passcode", {})
        print(f"合言葉: {r['passcode']}")
        print(f"（{r['expires_in'] // 60} 分・1 回きり。Claude から開いた同意のページに打つ。人に見せない）", file=sys.stderr)
    elif a.cmd == "oauth-list":
        grants = c.get("/api/oauth/grants")["grants"]
        if not grants:
            print("（つながりは無い）", file=sys.stderr)
        for g in grants:
            print(f"{g['id']}  {g['status']:<9} {g['client'][:24] or '(名前なし)':<24}  つないだ {g['created_at']}  "
                  f"最後に使った {g['last_used_at'] or '-'}  期限 {g['expires_at']}")
    elif a.cmd == "oauth-revoke":
        n = c.post(f"/api/oauth/grants/{a.grant_id}/revoke", {})["revoked"]
        print(f"{n} 件のつながりを切った" if n else "切る物が無かった（id を oauth-list で確かめる）")
    elif a.cmd == "transcript":
        for m in c.get(f"/api/tasks/{a.task_id}")["task"]["messages"]:
            print(f"--- [{m['role']}] {m['ts']}\n{m['content']}")


if __name__ == "__main__":
    main()
