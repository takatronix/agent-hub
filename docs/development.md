# 開発ガイド

コードの地図、処理の流れ、動かし方、テスト、拡張の手順、規約。

関連: [architecture](architecture.md)（設計の意図と用語）／[api](api.md)／[mcp-and-cli](mcp-and-cli.md)／[agents](agents.md)／[recipes](recipes.md)／[setup](setup.md)

- [方針](#方針)
- [コードマップ](#コードマップ)
- [処理の流れ（1 task の一生）](#処理の流れ1-task-の一生)
- [スレッドとロック](#スレッドとロック)
- [ローカルで最小構成を動かす](#ローカルで最小構成を動かす)
- [テスト](#テスト)
- [拡張手順](#拡張手順)
  - [アダプタ（`kind`）を追加する](#アダプタkindを追加する)
  - [レシピを追加する](#レシピを追加する)
  - [API ルートを追加する](#api-ルートを追加する)
  - [MCP ツールを追加する](#mcp-ツールを追加する)
  - [hubctl サブコマンドを追加する](#hubctl-サブコマンドを追加する)
  - [Web UI を触る](#web-ui-を触る)
  - [スキーマを変える](#スキーマを変える)
  - [カテゴリ / 採点ロジックを変える](#カテゴリ--採点ロジックを変える)
- [コーディング規約](#コーディング規約)

---

## 方針

- **依存ゼロ**。Python 3.9+ の標準ライブラリと SQLite だけ。Jetson でも `git clone` して動くことを崩さない（`pip install` を要求する変更は入れない）。
- **制御は決定論的に**。レシピ（[recipes.py](../agent_hub/recipes.py)）は状態機械であって AI ではない。賢さはプロンプトと、MCP を叩く Claude Code セッション側にある。
- **全部残す**。エージェントの出力は正規化した `messages` として全部 Hub に流し、UI で見られるようにする。アダプタを書くときも「最終回答だけ返す」ではなく途中経過を yield する。
- Hub は「手足（Runner）」と「記憶（台帳 + UI）」。それ以外の機能を Hub に足す前に、Claude Code 側でできないか考える。

---

## コードマップ

```
agent_hub/
  server.py     HTTP API + SSE + 静的 UI 配信 + リーパー + スケジューラ + 通知の発火
  store.py      SQLite 台帳。全テーブル（7）と CRUD、イベント発火、schedule の coalesce、古い messages の prune
  recipes.py    Orchestrator: single / parallel / review_panel / team の状態機械とプロンプト定数
  league.py     匿名採点: 別名(A/B/C)、JSON 抽出、カテゴリ推定、tally、leaderboard、recommend
  notify.py     Notifier: ntfy への fire-and-forget POST（別スレッド、失敗は握りつぶす）
  runner.py     Runner デーモン: claim → adapter 実行 → transcript POST → finish
  adapters.py   CLI/API ごとの変換器: claude / cursor / codex / kimi / grok / command / api / fake
  client.py     HubClient: urllib の薄い HTTP クライアント（Runner / hubctl / MCP 共通）
  mcp_server.py stdio MCP サーバ（JSON-RPC を手書き。12 ツール）
  cli.py        hubctl（11 サブコマンド）
  oauth.py      /mcp の OAuth（Claude のカスタムコネクタ用。HUB_MCP_OAUTH_URL が無ければ作られない）
  ui.py         INDEX_HTML 1 本（vanilla JS の SPA。CSS/JS 込みで Python 文字列）
  util.py       now_iso / new_id / dumps / loads / load_dotenv / truncate
bin/            hub, hub-runner, hub-mcp, hubctl（リポジトリ直下に cd し PYTHONPATH を通して python3 -m を exec するだけ）
deploy/         systemd unit ×2、install-runner.sh
examples/       runner.json（全 8 種別の例）、claude-code-mcp.json
tests/          11 ファイル（後述）
```

### モジュール間の依存

```
server ──→ recipes ──→ league
  │           │
  ├──→ store ←┘            runner ──→ adapters
  ├──→ notify              runner / cli / mcp_server ──→ client
  └──→ ui                  すべて ──→ util
```

`store` は他のどれにも依存しない。`recipes` は `store` を直接叩く（HTTP を経由しない）。Runner 側（`runner` / `adapters` / `client`）は Hub 側のモジュールを import しない。この分離は保つ。

### 各ファイルの要点

| ファイル | 見どころ |
|---|---|
| `server.py` | `Hub`（プロセス共有状態: store, Orchestrator, Notifier, SSE 購読者, long-poll 用 `Condition`）、`Handler._api` にルートが正規表現で並ぶ、`_authorized` に認証ルール、`reap_lost_tasks` に task 回収ルール、`_tick_schedules` / `_scheduler` に定期起動と日次 prune、`_maybe_notify` に通知方針 |
| `store.py` | `SCHEMA` が唯一のスキーマ定義。`_LockedConn` で 1 コネクションを RLock で直列化。書き込みメソッドは末尾で `emit()` して SSE に流す。`claim_next` / `finish_task`（`claimed_by` ガード・冪等）/ `requeue_task` / `cancel_queued` が task の状態遷移の全部。`claim_due_schedules` が schedule の coalesce |
| `recipes.py` | 冒頭のプロンプト定数群（すべて日本語）と `TRAITS`（kind ごとの個性）。`Orchestrator.start` が分岐、`on_task_finished` が「run の全 task が終わったら `_advance_<recipe>` を呼ぶ」だけ。各 `_advance_*` は `state.phase` で分岐する状態機械 |
| `league.py` | `parse_json_block` が「本文中の最後の JSON」を拾う要。`tally` が 1 run の成績、`leaderboard` が全 run（review_panel / parallel）の集計、`recommend` がキャスティング |
| `runner.py` | `AgentWorker`（エージェント 1 つ = スレッド 1 本）。`execute()` でアダプタの generator を回しつつ `flush()`、並行して `watch_cancel` が 10 秒ごとにキャンセル監視 + 30 秒ごと heartbeat |
| `adapters.py` | 関数 1 つ = `kind` 1 つ。`ADAPTERS` dict で登録。`_claude_like_events` が Claude Code / cursor-agent 共通の stream-json パーサ |
| `mcp_server.py` | `TOOLS` のタプル `(name, description, inputSchema, fn)` がそのまま `tools/list` になる |
| `ui.py` | `RECIPES` / `PHASES` 定数がレシピ選択 UI とフェーズ表示、`SCHEDINT` が定期実行の間隔選択肢、`MODELS` がモデル選択肢、`kindOf()` と `.c-<kind>` CSS がエージェント色。`jesc()` / `esc()` がエスケープ |

---

## 処理の流れ（1 task の一生）

```
Claude Code (MCP) / hubctl / Web UI / スケジューラ
   │ POST /api/runs {recipe, spec}
   ▼
server._api → Orchestrator.start() → store.create_run + create_task×N (status=queued)
                                            │ emit("task") → Hub.wakeup.notify_all()
   ┌────────────────────────────────────────┘
   ▼
Runner AgentWorker.run(): POST /api/tasks/claim {agents:[me], claimed_by:"me@host", wait:30}   ← long-poll（Hub 側は最長 55 秒）
   │ store.claim_next(): queued → running（原子的、古い順）
   ▼
AgentWorker.execute(): ADAPTERS[kind](prompt, workdir, cfg, res) を回す
   │ yield {role, content, data} → 20 件 or flush_interval ごとに POST /api/messages
   │ 並行: watch_cancel が GET /api/tasks/{id} を 10 秒ごと → running でなければ proc.kill()、30 秒ごと busy heartbeat
   ▼
POST /api/tasks/{id}/finish {status: done|failed, result, error, meta, claimed_by}
   │ store.finish_task → Orchestrator.on_task_finished(task)
   │   run の全 task が終端状態なら _advance_<recipe>(run, tasks)
   │     → 次フェーズの task を create_task（また Runner が claim）
   │     → または update_run(status=done/failed, summary=…)  → Hub._maybe_notify（ntfy）
   ▼
SSE /api/stream に run / task / message / artifact / agent / schedule イベント → UI がライブ更新
```

task の状態: `queued → running → done | failed | cancelled`。`running` からの復帰は `requeue_task`（リーパー）のみで、`queued` に戻すのは 1 回まで（`meta.retries`）。

run の状態: `running → done | failed | cancelled`。`state.phase` はレシピごと（[recipes.md](recipes.md)）。

---

## スレッドとロック

- **Hub**: `ThreadingHTTPServer`（リクエストごとにスレッド）+ リーパースレッド（60 秒周期）+ スケジューラスレッド（30 秒周期。日付が変わったら `prune_old(days=14)` も）+ Notifier スレッド（`HUB_NTFY_URL` があるときだけ）。
- **Store**: `sqlite3` コネクションは 1 本、`check_same_thread=False`、autocommit。全文を `RLock` で直列化。複数文をまとめて原子的にしたいときは `with store.lock:` で囲む（`claim_next`, `finish_task`, `claim_due_schedules`, `Orchestrator.on_task_finished` / `cancel` がそう）。
- **`on_task_finished` はロックを握ったまま advance する**。同じ瞬間に 2 つの finish が来ても、フェーズを 2 回進めない（レビュー task が二重に作られない）ため。advance 内で重い処理（外部 I/O）をしないこと。`cancel` も同じロックで run を先に `cancelled` にしてから task を落とす（途中で finish が来ても次フェーズを産まない）。
- **SSE**: 購読者ごとに `queue.Queue(maxsize=1000)`。`store.emit` → `Hub._on_event` → 全購読者へ `put_nowait`（満杯なら黙って落とす）。15 秒無音で `: ping`。
- **long-poll**: `/api/tasks/claim` は `Hub.wakeup`（`threading.Condition`）で待ち、`task` イベントで起こされる。
- **Runner**: エージェント 1 つ = `AgentWorker` スレッド 1 本（daemon）。同じエージェントが同時に 2 task を持つことはない。stderr は別スレッドで吸い出す（`_pump_stderr`、最後の 500 行だけ保持）。

---

## ローカルで最小構成を動かす

Hub と Runner を同じマシン・トークンなし・`fake` だけで。本番の Hub / Runner が同じマシンで動いていても衝突しないよう、**ポートを変え、Runner の設定は必ず `-c` で明示**する:

```bash
cd ~/agent-hub
mkdir -p /tmp/hubdev
cat > /tmp/hubdev/runner.json <<'EOF'
{"hub": "http://127.0.0.1:18765", "host": "dev",
 "agents": [{"name": "fake-a", "kind": "fake"}, {"name": "fake-b", "kind": "fake"}, {"name": "fake-c", "kind": "fake"}]}
EOF
HUB_HOST=127.0.0.1 HUB_PORT=18765 HUB_DATA_DIR=/tmp/hubdev HUB_LOG=1 bin/hub &     # .env より環境変数が優先
bin/hub-runner -c /tmp/hubdev/runner.json &
bin/hubctl --hub http://127.0.0.1:18765 panel "6*7 は?" --solvers fake-a,fake-b,fake-c
open http://127.0.0.1:18765/            # トークンなしなので ?token= 不要
```

> **`-c` を省略してはいけない理由**: Runner は `./runner.json` → `~/.agent-hub/runner.json` を自動で読み、`--agent` は**それに追加**する。さらに `runner.json` の `hub` / `token` は `HUB_URL` / `HUB_TOKEN` より優先される。本番 Runner が入っているマシンで `HUB_URL=… bin/hub-runner --agent fake-a=fake` とやると、本番 Hub に同名の `claude-<host>` がもう 1 本つながり、idle の heartbeat を見た Hub のリーパーが**本番で実行中の task を回収して二重実行**する（実際に起きた）。

`fake` アダプタはプロンプトに「レビュー」「最終回答」が含まれるかで返答を変えるので、`review_panel` / `team` の全フェーズが数秒で流れる。本物の CLI を混ぜるなら `/tmp/hubdev/runner.json` に `{"name": "claude-dev", "kind": "claude", "model": "opus"}` を足す（名前は本番と被らないものに）。

MCP サーバを手で叩く:

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  | HUB_URL=http://127.0.0.1:18765 bin/hub-mcp
```

---

## テスト

```bash
PYTHONPATH=. python3 -m unittest discover -s tests            # 全部（数秒）
PYTHONPATH=. python3 -m unittest tests.test_hub.EndToEndTest -v
PYTHONPATH=. python3 -m unittest tests.test_hub.StoreRecipeTest.test_review_panel_flow
```

外部ネットワークは使わない（外部プロセスは `test_grok_adapter` の偽 CLI と `git` だけ）。ただし HTTP 系のテスト（`EndToEndTest`、`test_server_fixes`、`test_schedule` の HTTP 部分）は **127.0.0.1 の空きポートに bind する**ので、ソケットを禁止したサンドボックスでは `PermissionError` になる。CI ではそのまま 1 行で足りる。

| ファイル / クラス | 何を守っているか | 使い方 |
|---|---|---|
| `test_hub.py` `StoreRecipeTest` | `review_panel` のフェーズ遷移、レビュー対象から自分の回答が除かれること、採点の集計、`auto_angles` の plan フェーズ、solver 1 人で失敗、cancel、claim の原子性/順序 | `Store` + `Orchestrator` を直接。`claim_next` → `finish_task` → `on_task_finished` を手で回す |
| `test_hub.py` `TeamTest` | `team` の plan → work → integrate → review → finalize、`parallel` の相互採点 | 同上 |
| `test_hub.py` `LeagueParseTest` | `parse_scores` / `parse_category` / `parse_adopted` / `guess_category` | 純関数 |
| `test_hub.py` `ReaperTest` | 迷子 task が 1 回 requeue → 2 回目で failed | `Hub(reaper=False)` で `reap_lost_tasks(agent_grace=0)` を直接呼ぶ |
| `test_hub.py` `EndToEndTest` | 本物の HTTP サーバ（port 0）+ 本物の `AgentWorker`（`fake`）で `review_panel` が完走、認証（write/read/wrong）、SSE が届く | `make_server("127.0.0.1", 0, hub)` + `HubClient` |
| `test_backend_fixes.py` | `finish_task` の `claimed_by` ガード（不一致は拒否・一致/未指定は通す）、終端状態への再 finish が冪等、cancel 後の finish が次フェーズを産まない | `Store` + `Orchestrator` |
| `test_server_fixes.py` | 必須キー欠落で 400、空ボディ POST 後も keep-alive が壊れない、`notify=on_report` は `{"notify": true}` があるときだけ通知 | HTTP（port 0） |
| `test_schedule.py` | schedule の作成 / due の claim で `next_at` が進む / 遅延の coalesce / toggle / delete / `last_run_id`、`prune_old` が完了 run の messages だけ消す、HTTP ライフサイクル、入力検証、1 つ壊れた schedule が他を止めない | `Store` 直接 + HTTP |
| `test_notify.py` | `HUB_NTFY_URL` 無しは no-op、本文の組み立て、日本語タイトルはヘッダでなく本文へ、failed のタグ | `Notifier` を `urlopen` 差し替えで |
| `test_league_fixes.py` | leaderboard が parallel（採点あり）を含み、採点なし parallel を除き、review_panel を従来どおり集計 | 純関数 |
| `test_ui_features.py` / `test_ui_fixes.py` | `ui.py` の文字列検査: 定期実行 UI と API 配線、通知トグル、`jesc` によるインラインハンドラのエスケープ、実況ライン、フリート描画、スクロール追従の回帰 | `INDEX_HTML` を文字列として検査 |
| `test_audit.py` | 流れの台帳の本体: 鎖がつながる、検証が書き換え・抜け・並べ替えを見つける、切り落とし・作り直しは witness で分かる、SQL の UPDATE / DELETE を断る、本文が入らない、書き込みスレッド（順番・1 行の失敗・flush）、設定の検査 | `Ledger` を直接。改ざんは sqlite を直に開いて行う |
| `test_flow.py` | 台帳の配線: 全レシピ・MCP・鍵違い・断り・枠外の書き込み・成果物・定期・回収・読み出しが行になる、集計がハブの DB と合う、エージェントの口から設定も行も変えられない、連鎖の深さ、印、過去分の作り直し | HTTP（port 0）+ `fake` の `AgentWorker` |
| `test_flow_ui.py` | `/flow`・`/settings` が配られる、台帳の文字がエスケープされる、インラインのハンドラが無い、外の物を読まない | `ui_flow.FLOW_JS` を文字列として検査 |
| `test_grok_adapter.py` | `grok` アダプタ: 引数（`--verbatim`・sandbox・許可）、stream-json の正規化、上限・許可なし・異常終了、`allow_remotes` で断る時は CLI を起動しないこと | 一時フォルダに偽の `grok` 実行ファイル（Python スクリプト）を置いて `run_grok` を直接。`git init` もするので `git` が要る |

### テストを書くときの型

- レシピの遷移は `StoreRecipeTest._finish_all` / `TeamTest._finish` のように「queued を claim → 望む `result` で finish → `on_task_finished`」を繰り返す。`result` に採点 JSON（`{"scores": …}` / `{"score": …}` / `{"angles": …}` / `{"assignments": …}` / `{"adopted": …}`）を含めるとパーサまで通る。
- HTTP を通したいときだけ `EndToEndTest` の `setUp` を真似る（`Hub(..., reaper=False, scheduler=False)` にしないとテスト中にリーパー / スケジューラが走る）。
- アダプタのテストは、実 CLI が要るので入っていない。新しいアダプタは「stream 1 行 → yield される dict」を切り出せる形（`_claude_like_events` のように `proc` を受け取る関数）にしておくと、`io.StringIO` を stdout 代わりに渡して単体テストできる。
- UI の変更は `test_ui_features.py` の型で「あるべきマーカー文字列が `INDEX_HTML` に含まれる」を足す（ブラウザ無しで回帰を止める）。

---

## 拡張手順

### アダプタ（`kind`）を追加する

例: 新しい CLI `foo` を `kind: "foo"` として使えるようにする。

1. **`adapters.py`** に generator 関数を書く。シグネチャは固定:
   ```python
   def run_foo(prompt: str, workdir: str | None, cfg: dict[str, Any], res: AdapterResult) -> Iterator[dict[str, Any]]:
       cmd = [cfg.get("bin", "foo"), "--json", *cfg.get("args", [])]
       proc = _spawn(cmd, workdir, _env(cfg.get("env")), stdin_text=prompt)
       res.proc = proc                                  # ← キャンセル時に kill されるために必須
       proc.stdin.write(prompt); proc.stdin.close()
       errs: list[str] = []; _pump_stderr(proc, errs)
       yield {"role": "system", "content": f"$ {shlex.join(cmd)}", "data": {"cwd": workdir}}
       last = ""
       for line in proc.stdout:
           ...                                          # 1 行 → {"role": ..., "content": ..., "data": {...}}
           yield {"role": "assistant", "content": text, "data": {}}
       res.exit_code = proc.wait()
       res.final = last                                 # ← これが task.result になる。空だと failed 扱い
       res.session_id = ...                             # 任意（resume 用）
       res.usage = {...}                                # 任意（UI の $ / トークン表示）
       if errs: yield {"role": "stderr", "content": "\n".join(errs[-60:]), "data": {}}
   ```
   - `role` は `assistant | thinking | tool_use | tool_result | system | stderr | result` のどれか（UI がこれで色分け・折りたたみする）。`tool_use` の `data` は `{"name", "input"}`、`tool_result` は `{"is_error"}` を入れると UI が活きる。
   - `cfg` は `runner.json` のエージェント定義 + `name`、さらに run ごとの `model` / `resume` 上書き（`runner.execute` が `task.meta` から詰める）。`model` を受けるなら `cfg.get("model")` を見る。
   - 出力は 8000 文字程度で切る（`[-8000:]`）。transcript は全部 SQLite に入る。
2. `ADAPTERS` に登録: `ADAPTERS["foo"] = run_foo`。
3. **`recipes.py` の `TRAITS`** に 1 行足す（配役・分担プロンプトに載る「個性」。ファイル操作可否は必ず書く）。
4. **`ui.py`**: `:root` の `--foo` 色、`.c-foo` / `.t-foo` クラスを足す（無いと灰色になるだけで動きはする）。
5. **`deploy/install-runner.sh`** の検出行に足す（任意。現状は claude / codex / kimi のみ）。
6. **`docs/agents.md`** にキーの表を足し、`examples/runner.json` に 1 例足す。
7. 「ローカルで最小構成を動かす」の `/tmp/hubdev/runner.json` に `{"name": "foo-dev", "kind": "foo"}` を足して Runner を `-c` で起動し、`hubctl --hub http://127.0.0.1:18765 dispatch foo-dev "hi"` → UI で transcript を確認。

`jsonl` 出力の CLI なら、コードを書かずに `kind: "command"` + `"jsonl": true` で済むことが多い（`_extract_text` が `text/content/message/result/output/delta` を拾う）。まず `command` で試してから専用アダプタを検討する。

### レシピを追加する

例: `recipe: "debate"`（2 人が交互に 2 往復）。

1. **`recipes.py`**
   - プロンプト定数を追加（日本語。最後に JSON を 1 つ出させる形にすると `league.parse_json_block` で拾える）。
   - `Orchestrator.start` に分岐を足し、`_start_debate(project, title, spec, created_by)` を書く: `spec` を正規化（既定値を埋めて `create_run(..., spec, state={"phase": "..."})`）→ 最初の task を `create_task(project, title, prompt, agent, run_id=..., step="<step名>", workdir=spec.get("workdir"), meta=_meta(spec, agent))` で作る。spec 不備は `ValueError`（API が 400 にする）。
   - `_advance_debate(run, tasks)` を書く。呼ばれるのは「run の全 task が終端状態になった瞬間」だけなので、`state["phase"]` と `by_step` で「今どこか」を判定し、次の task を作るか、`update_run(status="done", summary=..., state={..., "phase": "finished"})` で締める。失敗は `self._fail(run, reason)`。
   - **同じ `step` 名を別フェーズで使い回さない**（`by_step` で分けているため）。フェーズを進めたら必ず `update_run(state=...)` で `phase` を書き換える（書き換えないと次の finish で同じ分岐に入り二重に task を作る）。
   - `spec.models` によるモデル上書きは `_meta()` を通せば自動。
2. **`server.py`**: `POST /api/runs` は `recipe` をそのまま `Orchestrator.start` に渡すので変更不要。ただし **`POST /api/schedules` の recipe 許可リスト**（`("single", "parallel", "review_panel", "team")`）には足す。
3. **`mcp_server.py`**: `TOOLS` にツールを足す（`t_review_panel` を複製して `recipe` と `spec` を変える）。
4. **`cli.py`**: サブコマンドを足す（任意）。
5. **`ui.py`**: `RECIPES`（カード）と `PHASES`（フェーズ表示）に追加。`start` ハンドラの `spec` 組み立てに分岐を足す。
6. **`league.leaderboard`** は `review_panel` / `parallel` の run だけ集計する。新レシピの採点を成績に載せたいなら、`state.results` を `tally` で作ってそこに足す。
7. **`tests/test_hub.py`**: `TeamTest.test_team_flow` を型にして遷移テストを書く。
8. **`docs/recipes.md`** に spec とフェーズ遷移を追記。

### API ルートを追加する

`server.py` の `Handler._api` に `if path == ... and method == ...:` を 1 つ足す。

- パスパラメータは `m(r"/api/foo/([^/]+)")`（`re.fullmatch`）。クエリは `q1("key", default)`。ボディは `self._body()`（dict 以外は 400）。
- 返すのは `self._json(obj, status)`。エラーは `raise ApiError(404, "...")`。
- 認証は `_authorized` が一括で見る: `GET` と `/api/stream` は read トークンで通る、それ以外は write トークン。**副作用のある操作を `GET` にしない**（read トークンで叩けてしまう）。
- 台帳を書いたら `store` 側で `emit()` されるようにする（`Store` のメソッドは末尾で `emit` している。`Store` を迂回して SQL を書かない）。
- 新しい `event` 名を SSE に流すなら `Hub._on_event` の run_id 抽出（`for key in ("run", "task", "message", "artifact")`）に加える（加えないと filter なしの購読にしか届かない。`agent` / `schedule` はわざとそうしている）。
- `docs/api.md` に行を足す。

### MCP ツールを追加する

`mcp_server.py` の `TOOLS` に `(name, description, inputSchema, fn)` を追加するだけ。`fn(args: dict) -> Any` は JSON 化できるものを返す（`indent=1` で文字列化されて `content[0].text` に入る）。

- 待ち系は `_wait_run(c, run_id, timeout)` を使い、結果は `_run_summary(run)` で揃える（`url` を必ず含める — Claude Code に run URL を報告させる運用のため）。
- 長い本文は `truncate()` で切る（transcript は 40000 字、summary は 20000 字が現状の目安）。
- description は Claude Code が「いつ使うか」を決める材料。動詞で始め、既定の挙動（wait するか等）を書く。
- `docs/mcp-and-cli.md` の表に足す。

### hubctl サブコマンドを追加する

`cli.py` の `sub.add_parser(...)` と `elif a.cmd == "...":` の対を足す。run を作る系は `wait(c.post("/api/runs", {...})["run"])` に渡すと `--no-wait` と進捗表示がついてくる。

### Web UI を触る

`ui.py` の `INDEX_HTML` 1 本（CSS → HTML → JS の順）。ビルド不要、Hub を再起動すれば反映。

- データは全部 `api()` 経由で `/api/*` から取り、`connect(runId)` の SSE で差分更新する。UI 専用のエンドポイントは作らない（同じ API を hubctl / MCP が使う）。
- 文字列は `esc()` を通す。インラインハンドラ（`onclick="...('${x}')"`）に埋める値は `jesc()` を通す（transcript にはコードや HTML が含まれる。XSS 監査で直した箇所）。
- スマホ幅（〜640px）とタブレット（〜980px）でレイアウトが変わる。`@media` を壊していないか両方で見る。
- Google Fonts に依存している（オフラインではフォールバック）。それ以外の外部リソースは足さない。
- 変更したら `test_ui_features.py` / `test_ui_fixes.py` を通し、新しい機能にはマーカー検査を足す。

### スキーマを変える

`store.py` の `SCHEMA` は `CREATE TABLE IF NOT EXISTS` だけで、**既存 DB への列追加は自動では走らない**。列を足すなら `Store.__init__` に冪等なマイグレーションを 1 行足す:

```python
try:
    self._conn.execute("ALTER TABLE tasks ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
except sqlite3.OperationalError:
    pass  # already there
```

JSON で済む情報（`run.spec` / `run.state` / `task.meta` / `message.data` / `agent.meta`）は列を増やさず JSON に入れるのが基本。`meta.model` / `meta.review` / `meta.angle` / `meta.duration_s` / `spec.notify` / `spec.parent_run` がその例。

### カテゴリ / 採点ロジックを変える

- カテゴリを増やす: `league.CATEGORIES` / `CATEGORY_JA` / `_KEYWORDS`、`recipes.SOLVE_PROMPT` の `カテゴリ: <...>` 一覧、`mcp_server` の `recommend_agents` は `CATEGORIES` を enum に使うので自動。
- 採点の抽出は `parse_scores`（`{"scores": {"A": 7}, "best": "A"}`）。プロンプト側の JSON 形を変えるならここと `tally` を同時に。
- `recommend` の重み（`avg + 0.5*best + 0.7*adopted`、ベンダー多様性優先）は `league.recommend` の `score()`。

---

## コーディング規約

- Python 3.9 互換。`from __future__ import annotations` を各ファイル先頭に置き、型は `str | None` / `dict[str, Any]` 形式で書く（実行時評価されないので 3.9 で動く）。`match` 文や 3.10+ の標準ライブラリ API は使わない。
- 依存追加なし。`urllib` / `sqlite3` / `http.server` / `threading` / `json` で組む。
- ユーザーに見える文字列（プロンプト、UI、hub の system メッセージ）は日本語。ログ（`runner.log`, 例外文）は英語のまま。
- 例外は握りつぶさず、`# noqa: BLE001` を付けた広い `except` は「ループを止めないため」に限る（Runner のリトライ、SSE 配送、スケジューラ、通知）。
- 1 ファイルの責務を守る: Hub 側と Runner 側を混ぜない、`Store` 以外で SQL を書かない、`ui.py` から新 API を要求しない。
- 変更したら `PYTHONPATH=. python3 -m unittest discover -s tests` を通す。レシピ・store・server を触ったならテストも足す。
- ドキュメント: 挙動を変えたら対応する `docs/*.md`（[api](api.md) / [mcp-and-cli](mcp-and-cli.md) / [agents](agents.md) / [recipes](recipes.md) / [setup](setup.md) / [architecture](architecture.md)）と README を同じコミットで直す。行数・件数のような腐りやすい数字は書かない。
