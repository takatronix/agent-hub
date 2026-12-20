# MCP と hubctl リファレンス

AI クライアント向けの stdio MCP server（`bin/hub-mcp`）と、人が端末から操作する `hubctl`（`bin/hubctl`）。どちらも同じ [HTTP API](api.md) を利用する。

関連: [api](api.md)（裏で叩くルート）／[recipes](recipes.md)（各ツールが作る run の中身）／[setup §6](setup.md#6-claude-code--cli-から繋ぐ)（導入）

## 共通の接続設定

| 環境変数 | 用途 | 既定値 |
|---|---|---|
| `HUB_URL` | MCP / CLI が接続する Hub | `http://127.0.0.1:8765` |
| `HUB_TOKEN` | `Authorization: Bearer` に入れるトークン | 未設定 |
| `HUB_PUBLIC_URL` | MCP の返り値に載せる閲覧用 URL | `HUB_URL`、さらに未設定なら `http://127.0.0.1:8765` |

リポジトリ直下（`bin/*` が `cd` する先）の `.env` も読む。`hubctl --hub ... --token ...` は CLI でだけ使える上書き。

## MCP server

実体は `agent_hub.mcp_server`、ラッパーは `bin/hub-mcp`、`pip install -e .` 時の entry point は `hub-mcp`。通信は stdin/stdout の 1 行 1 JSON-RPC。

Claude Code へ追加する例:

```bash
claude mcp add --scope user agent-hub \
  -e HUB_URL=http://<hub>:8765 \
  -e HUB_TOKEN=<HUB_TOKEN> \
  -e HUB_PUBLIC_URL=http://<hub>:8765 \
  -- ~/agent-hub/bin/hub-mcp
```

設定ファイル形式は [examples/claude-code-mcp.json](../examples/claude-code-mcp.json)（`command` は絶対パスで書く）。

### 共通の返り値

MCP の tool 成功結果は text content 1 件。text は次のように整形された JSON 文字列。

```json
{
  "content": [{
    "type": "text",
    "text": "{\n \"run_id\": \"run_...\", ...\n}"
  }]
}
```

`dispatch` / `review_panel` / `team` / `parallel` / `get_run` / `wait_run` は基本的に次の `RunSummary` を返す。

```json
{
  "run_id": "run_c364b4e20bca",
  "status": "done",
  "recipe": "single",
  "title": "API example",
  "phase": "finished",
  "url": "http://hub-host:8765/runs/run_c364b4e20bca",
  "tasks": [{
    "id": "task_0412771b3dd3",
    "step": "run",
    "agent": "codex-mac",
    "status": "done",
    "error": null
  }],
  "summary": "OK"
}
```

`summary` は最大 20,000 文字。待機系の `timeout` は run を cancel せず、期限時点の `running` summary を返す。待機中は 5 秒間隔で Hub を poll する。`url` は Claude Code がユーザーに run URL を報告するためのもの。

### 全 12 ツール

表中の「省略時」は MCP schema 自体の default annotation ではなく、実装が適用する値。

| Tool | 必須引数 | 任意引数と省略時 | 返り値 |
|---|---|---|---|
| `list_agents` | なし | `include_offline=false` | agent の配列。各要素は `{name,kind,host,status,online}` |
| `dispatch` | `agent:string`, `prompt:string` | `workdir`, `model`, `project="default"`, `title=prompt先頭60文字`, `wait=true`, `timeout=1800` | single run の `RunSummary` |
| `review_panel` | `prompt:string`, `solvers:string[]` | `reviewers`, `synthesizer`, `models={}`, `angles={}`, `auto_angles=true`, `planner`, `workdir`, `project="default"`, `title=prompt先頭60文字`, `wait=true`, `timeout=3600` | review_panel run の `RunSummary` |
| `team` | `prompt:string`, `members:string[]` | `integrator`, `reviewers`, `models={}`, `workdir`, `project="default"`, `title=prompt先頭60文字`, `wait=true`, `timeout=3600` | team run の `RunSummary` |
| `parallel` | `prompt:string`, `agents:string[]` | `workdir`, `project="default"`, `title=prompt先頭60文字`, `wait=true`, `timeout=1800` | parallel run の `RunSummary` |
| `get_run` | `run_id:string` | `include_results=false` | `RunSummary`。指定時は `results` も追加 |
| `wait_run` | `run_id:string` | `timeout=1800` | terminal または timeout 時点の `RunSummary` |
| `get_task_transcript` | `task_id:string` | `roles=["assistant","tool_use","result","stderr"]` | `{task,transcript}` |
| `recommend_agents` | なし | `prompt=""`, `category=自動判定`, `k=3` | `{category,solvers,synthesizer,reason}` |
| `leaderboard` | なし | なし | agent 名を key とする leaderboard object |
| `list_runs` | なし | `project`, `limit=20` | run 概要の配列 |

#### `list_agents`

online agent だけを返す。`include_offline:true` なら offline も含める。

```json
{"include_offline": true}
```

```json
[
  {"name":"codex-mac","kind":"codex","host":"macstudio","status":"idle","online":true}
]
```

#### `dispatch`

1 agent に single recipe を送る。`model` は run の `spec.models[agent]` に変換される。claude は `opus` / `fable` / `sonnet`、codex は `gpt-6-astra` などのモデル名で、`gpt-6-astra@ultra` のように `モデル@effort` と書くと reasoning effort も指定できる。`workdir` は Runner が動くマシン上の絶対パスを指定する。

```json
{
  "agent": "codex-mac",
  "prompt": "テストを実行して失敗を要約して",
  "workdir": "/srv/project",
  "model": "gpt-6-astra@ultra",
  "project": "backend",
  "wait": true,
  "timeout": 1200
}
```

#### `review_panel`

複数 solver の独立回答、相互 review、synthesizer による統合を実行する。`models` / `angles` は agent 名を key にする。

```json
{
  "prompt": "SLAM のループクロージャ失敗を診断して",
  "solvers": ["claude-a", "codex-b", "kimi-c"],
  "reviewers": ["claude-a", "codex-b", "kimi-c"],
  "synthesizer": "claude-a",
  "models": {"claude-a":"opus", "codex-b":"gpt-6-astra@ultra"},
  "auto_angles": true,
  "planner": "claude-a",
  "workdir": "/srv/robot",
  "timeout": 3600
}
```

`auto_angles:true` **かつ `angles` が空**のとき、planner task（配役）を先に走らせる。`angles` を指定した場合はその配役で即 solve に入る（planner は走らない）。recipe のフェーズと失敗条件は [recipes.md](recipes.md#review_panel)。

#### `team`

leader による分担、members の並列作業、integrator の統合、review、finalize を行う。共同で成果物を作る用途の既定選択。planner は integrator（HTTP 直接なら `spec.planner` で変更可）。

```json
{
  "prompt": "README と運用ドキュメントを整理して",
  "members": ["claude-a", "codex-b", "kimi-c"],
  "integrator": "claude-a",
  "reviewers": ["codex-b", "kimi-c"],
  "models": {"claude-a":"opus", "codex-b":"gpt-6-astra@ultra"},
  "workdir": "/srv/project",
  "wait": false
}
```

#### `parallel`

全 agent に同じ prompt を送り、2 agent 以上なら匿名の cross-score へ進む。統合回答は作らない。

```json
{
  "prompt": "この API 設計をレビューして",
  "agents": ["claude-a", "codex-b", "kimi-c"],
  "project": "backend",
  "workdir": "/srv/project"
}
```

#### `get_run` と `wait_run`

```json
{"run_id":"run_c364b4e20bca","include_results":true}
```

`get_run(include_results=true)` は次の field を追加する。key は `step/agent`、各文字列は最大 12,000 文字。同じ step と agent の task が複数ある場合は後の値で上書きされる。

```json
{
  "results": {
    "solve/codex-mac": "回答本文",
    "review/claude-a": "レビュー本文"
  }
}
```

`wait_run` の入力:

```json
{"run_id":"run_c364b4e20bca","timeout":600}
```

#### `get_task_transcript`

```json
{
  "task_id": "task_0412771b3dd3",
  "roles": ["assistant", "tool_use", "result", "stderr", "system"]
}
```

返り値の `task` は `{id,agent,step,status,error}`。選択した message を `[role] content` の行へ変換し、各 message を 1,500 文字、transcript 全体を末尾 40,000 文字に制限する。

```json
{
  "task": {
    "id":"task_0412771b3dd3","agent":"codex-mac",
    "step":"run","status":"done","error":null
  },
  "transcript":"[assistant] working\n[result] OK"
}
```

#### `recommend_agents`

```json
{"prompt":"READMEを整理する","category":"docs","k":3}
```

`category` は `algorithm` / `robotics` / `debugging` / `design` / `docs` / `math` / `data` / `web` / `infra` / `other` のいずれか。省略時は prompt から推定する。online かつ fake でない agent から、成績と vendor diversity を使って選ぶ（[recipes.md](recipes.md#配役の推薦--recommendboard-category-online-k3)）。`review_panel` の前に呼ぶ想定。

```json
{
  "category":"docs",
  "solvers":["codex-mac","claude-a","kimi-c"],
  "synthesizer":"codex-mac",
  "reason":{"codex-mac":8.2,"claude-a":7.5,"kimi-c":5.0}
}
```

#### `leaderboard`

返り値は HTTP API の `{leaderboard:...}` wrapper を外した object。

```json
{
  "codex-mac": {
    "docs": {"avg":8.2,"n":5,"best":2,"adopted":1,"runs":3,"time":42},
    "all": {"avg":7.8,"n":9,"best":3,"adopted":2,"runs":5,"time":47}
  }
}
```

まだ採点がなければ `{}`。

#### `list_runs`

```json
{"project":"backend","limit":10}
```

```json
[
  {
    "id":"run_c364b4e20bca","title":"API example","recipe":"single",
    "status":"done","created_at":"2026-08-27T05:28:05.929Z",
    "url":"http://hub-host:8765/runs/run_c364b4e20bca"
  }
]
```

### MCP のエラー

tool 実行中の HTTP error や引数不足などは JSON-RPC 自体を失敗させず、`isError:true` の tool result にする。

```json
{
  "isError": true,
  "content": [{"type":"text","text":"RuntimeError: hub 401 on GET /api/agents: unauthorized"}]
}
```

未知の tool 名は JSON-RPC error `-32601`。MCP server は待機中の run を保持しているだけなので、クライアント切断で run は cancel されない。

手で叩いて動作確認する:

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  | HUB_URL=http://127.0.0.1:8765 bin/hub-mcp
```

## リモート MCP（HTTP）— Grok など

Hub 本体が `POST /mcp` で同じ 12 ツールを **Streamable HTTP**（セッションなし・応答は JSON）で出す。stdio の `bin/hub-mcp` を立てられないクライアント（Grok の Connect Apps、ブラウザ上の AI など）はこちらにつなぐ。

| | stdio（`bin/hub-mcp`） | HTTP（`POST /mcp`） |
|---|---|---|
| 認証 | `HUB_TOKEN` を env で | `Authorization: Bearer` に `HUB_TOKEN` か **`HUB_MCP_TOKEN`** |
| 待つツール（`dispatch` / `review_panel` / `team` / `parallel` / `wait_run`）の上限 | `timeout` 引数どおり（既定 30〜60 分） | **`HUB_MCP_MAX_WAIT` 秒（既定 45）で打ち切る**。打ち切られた run は `status: "running"` と `hint` 付きで返るので、`wait_run` / `get_run(include_results=true)` で続きを取る |
| `GET /mcp` / `DELETE /mcp` | — | 405（サーバー発のストリームもセッションも持たない） |
| 通知（`notifications/initialized` など） | 返事なし | `202` 空ボディ |

`HUB_MCP_TOKEN` は `/mcp` **だけ**で通る専用トークン。公開する口の鍵を Runner や UI の `HUB_TOKEN` と分けておき、漏れたらそれだけ替える。

### 公開のしかた（Tailscale Funnel）

Hub 全体を出さず、`/mcp` のパスだけを Funnel に載せる。**Grok(xAI)の接続元は 443 番にしか届かない**（8443 / 10000 だと TLS の段階で失敗し、Hub に要求が 1 つも来ない）ので、`/mcp` は 443 に置く。Funnel はポート単位で公開になるため、443 で tailnet 向けに出していたもの（Hub の画面など）は別のポートへ移してから:

```bash
tailscale serve --bg --https=9443 http://127.0.0.1:8765          # 画面は 9443（tailnet only）へ。HUB_PUBLIC_URL も :9443 に
tailscale serve --https=443 --set-path / off                       # 443 から画面を外す（先に外す = 画面を公開しない）
tailscale funnel --bg --https=443 --set-path /mcp http://127.0.0.1:8765/mcp
tailscale funnel status          # https://<node>.<tailnet>.ts.net/mcp (Funnel on) と :9443 (tailnet only) が見える
```

戻すときは `tailscale funnel --https=443 off`。

### Grok（grok.com → 設定 → Connect Apps → MCP サーバーを追加）

| 欄 | 入れる値 |
|---|---|
| 名前 | `agent-hub` |
| サーバー URL | `https://<node>.<tailnet>.ts.net/mcp`（443。ポート付きは届かない） |
| ヘッダー | Key `Authorization` / 値 `Bearer <HUB_MCP_TOKEN>` |

保存後、Grok の会話で「agent-hub の list_agents で誰がいるか見て」などと頼むとツールが呼ばれる。run の URL（`HUB_PUBLIC_URL`）は tailnet 内の名前のままなので、Grok が示すリンクは自分の端末で開く。

手で叩いて確かめる:

```bash
curl -s https://<node>.<tailnet>.ts.net/mcp -H "Authorization: Bearer $HUB_MCP_TOKEN" \
  -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -c 300
```

### Claude のカスタムコネクタ（OAuth）

Claude のアプリ（claude.ai / デスクトップ / Claude Duet など）の「接続 → カスタムコネクタを追加」は **URL と名前だけ**で、`Authorization` ヘッダーを入れる欄が無い。こういうクライアントのために、`/mcp` に OAuth を足せる。**既定はオフ**で、オフの間は上の Bearer だけの動きと何も変わらない。オンにしても Bearer の鍵（`HUB_TOKEN` / `HUB_MCP_TOKEN`）はそのまま通る。

| | |
|---|---|
| オンにする | Hub の `.env` に `HUB_MCP_OAUTH_URL=https://<node>.<tailnet>.ts.net/mcp`（**外から見た** `/mcp` の URL。443、末尾は `/mcp`）を書いて Hub を再起動。起動ログに `oauth: /mcp の OAuth はオン` と出る。`HUB_TOKEN` が無い Hub ではオンにならない |
| サインインできる人 | **Hub の書き込みトークンを持つ人（オーナー）だけ**。同意のページに、`hubctl oauth-code` が出す合言葉（5 分・1 回きり・5 回まちがえると捨てる）を打つ。パスワードは作らない |
| OAuth の客ができる事 | `HUB_MCP_TOKEN` の客と同じ: `POST /mcp` の 12 ツールだけ。`/api/…` も画面も開かない。トークンは `Authorization` ヘッダーでだけ受ける |
| 客の登録 | 動的なクライアント登録（RFC 7591、公開クライアント）。登録できる戻り先は Claude の公式の `https://claude.ai/api/mcp/auth_callback` **だけ**（完全一致）。登録しただけでは何もできない（合言葉が無ければトークンは出ない）。1 時間に 10 件・全部で 50 件まで |
| 認可コード | 1 回きり・2 分・PKCE（S256）必須。使い済みのコードがもう一度来たら、そのつながりを切る |
| トークン | アクセス 1 時間 ＋ 更新トークン 30 日（使うたびに新しい物に替わる。替えた後の古い物が 30 秒より後に来たら、漏れたと見てそのつながりを切る）。DB に置くのは SHA-256 のハッシュだけ |
| 記録 | 合言葉・コード・トークン・PKCE の値・state は、ログにも画面にも出さない。Hub のログには「客を登録した／オーナーが許可した／つながった／切った／断った戻り先」だけが出る |

道（オンの時だけ開く。どれも鍵なしで届く）:

| 道 | 役目 |
|---|---|
| `GET /.well-known/oauth-protected-resource/mcp`（と `/mcp` なし） | 保護された資源のメタデータ（RFC 9728）。鍵なしの `POST /mcp` の 401 が `WWW-Authenticate: Bearer resource_metadata="…"` でここを指す |
| `GET /.well-known/oauth-authorization-server` | 認可サーバーのメタデータ（RFC 8414） |
| `POST /mcp/oauth/register` | 客の登録 |
| `GET` / `POST /mcp/oauth/authorize` | 同意のページ（合言葉を打つ） |
| `POST /mcp/oauth/token` | コード → トークン、更新 |

#### 外への出し方（Tailscale Funnel）

Claude は **Anthropic のサーバーから**つなぎに来る（アプリを動かしている端末からではない）ので、発見用の道もインターネットから届く必要がある。Funnel のパスは「そのパスと、その下」に効くので、`/mcp/oauth/…` は今の `/mcp` の行でもう届く。足すのは発見用の 2 行だけ:

```bash
tailscale funnel --bg --https=443 --set-path /.well-known/oauth-protected-resource   http://127.0.0.1:8765/.well-known/oauth-protected-resource
tailscale funnel --bg --https=443 --set-path /.well-known/oauth-authorization-server http://127.0.0.1:8765/.well-known/oauth-authorization-server
tailscale funnel status
```

外すときは `tailscale funnel --https=443 --set-path /.well-known/oauth-protected-resource off`（もう 1 行も同じ）。OAuth がオフの Hub は、これらの道に今まで通り 401 を返す。

#### Claude の画面に入れる物

| 欄 | 入れる値 |
|---|---|
| 名前 | `agent-hub` |
| URL | `https://<node>.<tailnet>.ts.net/mcp`（`HUB_MCP_OAUTH_URL` と同じ） |

追加して「接続」を押すとブラウザに Hub の同意のページが開く。Hub のマシンで `bin/hubctl oauth-code` を実行し、出た合言葉を打って「許可する」。**自分で Claude から始めた接続でない同意のページには、合言葉を打たない**（合言葉を打つ事が「この相手に 12 ツールを渡す」の意味になる）。

#### 見る・切る

```bash
bin/hubctl oauth-code                 # 合言葉を出す（5 分・1 回きり。前の物は無効になる）
bin/hubctl oauth-list                 # つないだ客: id / 状態 / 名前 / つないだ時刻 / 最後に使った時刻 / 期限
bin/hubctl oauth-revoke <id>          # 1 つ切る（すぐ効く）。all で全部
```

OAuth ごと止めるには `.env` の `HUB_MCP_OAUTH_URL` を消して Hub を再起動する（つながりの記録は DB に残るが、オフの間は通らない）。

## hubctl

インストール済みなら `hubctl`、checkout から直接なら `bin/hubctl` を使う。

```text
hubctl [--hub HUB_URL] [--token TOKEN] <subcommand> ...
```

global option は subcommand より前に置く。

```bash
bin/hubctl --hub http://<hub>:8765 --token "$HUB_TOKEN" agents
```

### 全 11 サブコマンド

| Subcommand | 引数・option | 動作と出力 |
|---|---|---|
| `agents` | なし | 全 agent を `●/○ name kind host status` で表示 |
| `runs` | `--project PROJECT` | 新しい順に `id status recipe created_at title` を表示。API の既定で最大 50 件 |
| `run` | `RUN_ID`, `--results` | 通常は run の主要 fields と summary。`--results` は全 task の result / error |
| `dispatch` | `AGENT PROMPT`, `--workdir`, `--project default`, `--no-wait` | single run を作成 |
| `panel` | `PROMPT`, `--solvers CSV` 必須、`--reviewers CSV`, `--synthesizer`, `--workdir`, `--project default`, `--title`, `--no-wait` | review_panel run を作成（`auto_angles` は渡さない = 配役なし） |
| `parallel` | `PROMPT`, `--agents CSV` 必須、`--workdir`, `--project default`, `--no-wait` | parallel run を作成 |
| `cancel` | `RUN_ID` | run を cancel し、返された `{run}` を JSON 表示 |
| `transcript` | `TASK_ID` | 全 message を `--- [role] ts` と本文で表示 |
| `oauth-code` | なし | `/mcp` の OAuth の同意ページに打つ合言葉を出す（[OAuth](#claude-のカスタムコネクタoauth)。OAuth がオフの Hub では「オフ」と言って終わる） |
| `oauth-list` | なし | OAuth でつないだ客の一覧（トークンは出ない） |
| `oauth-revoke` | `GRANT_ID` または `all` | つながりを切る |

`team`、recommend、leaderboard、schedule、project、artifact を直接操作する hubctl subcommand は無い。これらは MCP、Web UI、または [HTTP API](api.md) を使う。

### `agents`

```bash
bin/hubctl agents
```

```text
● claude-a        claude   macmini      idle
○ codex-old       codex    old-host     idle
```

`●` は直近 90 秒以内に heartbeat がある online、`○` は offline。

### `runs`

```bash
bin/hubctl runs
bin/hubctl runs --project backend
```

```text
run_c364b4e20bca  done      single        2026-08-27T05:28:05  API example
```

### `run`

```bash
bin/hubctl run run_c364b4e20bca
bin/hubctl run run_c364b4e20bca --results
```

通常表示は `id`, `title`, `recipe`, `status`, `state`, `created_at` の JSON に続けて summary を出す。`--results` は task ごとに次の形式。

```text
##### run / codex-mac [done]
OK
```

### `dispatch`

```bash
bin/hubctl dispatch codex-mac \
  "テストを全部走らせて失敗を要約して" \
  --workdir /srv/project --project backend
```

### `panel`

CSV に空白を入れない。

```bash
bin/hubctl panel "SLAM のループクロージャ失敗を診断して" \
  --solvers claude-a,codex-b,kimi-c \
  --reviewers claude-a,codex-b,kimi-c \
  --synthesizer claude-a \
  --workdir /srv/robot \
  --project robotics \
  --title "Loop closure review"
```

### `parallel`

```bash
bin/hubctl parallel "この API 設計をレビューして" \
  --agents claude-a,codex-b,kimi-c \
  --workdir /srv/project --project backend
```

### 待機表示と `--no-wait`

`dispatch` / `panel` / `parallel` は既定で 3 秒ごとに run を取得し、terminal になるまで待つ。URL、phase、未完了 task、最終 status は stderr、最終 summary は stdout に出す。CLI 側の timeout は無い。

```text
run run_c364b4e20bca -> http://hub-host:8765/runs/run_c364b4e20bca
  [run] run/codex-mac:running
== done ==
```

`--no-wait` は作成直後に戻る。この場合も run URL は stderr に出るが、run JSON や summary は stdout に出さない。後から `hubctl run RUN_ID` で確認する。

### `cancel`

```bash
bin/hubctl cancel run_c364b4e20bca
```

queued と running の task も cancel される。実行中プロセスの停止は Runner が task の状態変化を検知して行う（最大 10 秒）。

### `transcript`

```bash
bin/hubctl transcript task_0412771b3dd3
```

```text
--- [assistant] 2026-08-27T05:28:05.930Z
working
--- [result] 2026-08-27T05:28:05.931Z
OK
```

MCP の `get_task_transcript` と違い、role filter や文字数制限はなく、task に保存された全 message を表示する。
