# agent-hub

複数ベンダーの AI コーディングエージェント（Claude Code / Codex / Kimi / Cursor / Grok …）を、複数マシン・複数アカウントにまたがって協調させる小さなハブ。
AI 同士が何をやりとりしたかを全部記録し、Web UI で横並び／時系列に見られる。

依存ゼロ（Python 3.9+ 標準ライブラリ + SQLite）。Jetson / ARM でもそのまま動く。

```
あなたの Claude Code セッション（オーケストレーター＝頭脳）
   │  MCP: team / review_panel / parallel / dispatch / recommend_agents …
   ▼
[Hub]  1 台に常駐（Tailscale 内）: SQLite 台帳 + HTTP API + SSE + Web UI + レシピ + スケジューラ
   ▲  long-poll で task を取りに来る          ▲ transcript を逐次 POST
   │                                          │
[Runner] 各マシンに常駐 ── claude -p / codex exec / kimi / cursor-agent / OpenAI 互換 API を起動して流す
   aspa1: claude-aspa1, codex-aspa1, kimi-aspa1
   mac:   claude-acctA, claude-acctB     ← CLAUDE_CONFIG_DIR でアカウント切替
```

## なぜ Claude Code 内蔵のサブエージェントではなく、これか

- **別ベンダーの視点を混ぜる** — Codex / Kimi / Grok を Claude Code 内蔵機能からは呼べない。
- **別マシン・別アカウントに広げる** — 内蔵のサブエージェントは 1 セッション 1 アカウント 1 マシンの中。
- **やりとりを永続化する** — 内蔵のサブエージェント会話はセッションが消えたら見えない。hub は全部台帳に残す。

制御の賢さは Claude Code に任せ、hub は「手足（Runner）」と「記憶（台帳＋UI）」だけを持つ。
再現したい協働の型は決定論的な**レシピ**として hub に固定してある。

## レシピ

| recipe | UI 表示 | 動き |
|---|---|---|
| `team` | 協力分担 | リーダーが分担 → 全員が並行作業 → 統合 → 全員レビュー → 仕上げ。**何かを一緒に作るときの既定** |
| `review_panel` | 三者評価 | 全員が同じ課題を独立に解く → 匿名で相互採点 → synthesizer が統合。検証・答え合わせ向け |
| `parallel` | 並列＋採点 | 同じ課題を全員に投げて回答を並べ、匿名で相互採点（統合はしない） |
| `single` | 単独 | 1 人に 1 つ頼む |

`review_panel` / `parallel` の採点は**リーグ表**（エージェント別・カテゴリ別の成績）に積まれ、次の配役（`recommend_agents`）に使われる。
フェーズ遷移・spec・採点の仕組みは [docs/recipes.md](docs/recipes.md)。

## 5 分クイックスタート（1 台・実 CLI 不要）

手元 1 台に Hub と `fake` エージェント（ダミー）を立てて、配線とレシピの流れを確認する最短ルート。

```bash
git clone <this repo> ~/agent-hub && cd ~/agent-hub
cp .env.example .env         # HUB_TOKEN / HUB_READ_TOKEN を決める（行末コメントは書けない）
bin/hub                      # → agent-hub listening on http://0.0.0.0:8765  (auth: token)
```

別ターミナルで、実 CLI 不要のダミーエージェントを 3 つ:

```bash
cd ~/agent-hub
bin/hub-runner --agent fake-a=fake --agent fake-b=fake --agent fake-c=fake
bin/hubctl agents                                      # ● fake-a / fake-b / fake-c が online
bin/hubctl panel "6*7 は?" --solvers fake-a,fake-b,fake-c   # solve → review → synthesize が数秒で流れる
```

ブラウザで `http://localhost:8765/?token=<HUB_TOKEN>` を開くと、いまの run がライブで見える。
UI からミッションを**作る**には書き込みトークン `HUB_TOKEN` 付きで開く。`HUB_READ_TOKEN` は**閲覧専用**（POST は 401）。

ここまで通れば配線は正しい。あとは `fake` を実エージェントに置き換える:

```bash
# 各マシンで（claude / codex / kimi / cursor を検出して ~/.agent-hub/runner.json を生成し、systemd があれば常駐化）
git clone <this repo> ~/agent-hub && cd ~/agent-hub
deploy/install-runner.sh http://<hub-tailscale-ip>:8765 <HUB_TOKEN>
```

Hub / Runner の導入・常駐化・複数アカウントは [docs/setup.md](docs/setup.md)、`runner.json` のエージェント定義（種別 `claude` / `codex` / `api` / `command` / `kimi` / `cursor` / `grok` / `webhook` / `fake`）は [docs/agents.md](docs/agents.md)。

## Claude Code から使う（MCP）

```bash
claude mcp add --scope user agent-hub \
  -e HUB_URL=http://<hub>:8765 -e HUB_TOKEN=<HUB_TOKEN> -- ~/agent-hub/bin/hub-mcp
```

ツール（12）: `list_agents` / `dispatch` / `team` / `review_panel` / `parallel` / `get_run` / `wait_run` / `get_task_transcript` / `list_runs` / `recommend_agents` / `leaderboard` / `submit_result`（Webhook 型の bot が答えを返す用）

同じ 12 ツールは Hub 本体の **`POST /mcp`（Streamable HTTP）** でも出している。Grok の「Connect Apps → MCP サーバーを追加」のようなリモート MCP クライアントは、こちらに URL と `Authorization: Bearer <HUB_MCP_TOKEN>` ヘッダーでつなぐ。手順は [docs/mcp-and-cli.md](docs/mcp-and-cli.md#リモート-mcphttp--grok-など)。
Claude のアプリの「カスタムコネクタ」（URL と名前だけを入れる欄。鍵は入れられない）からは、`/mcp` の OAuth をオンにしてつなぐ（既定はオフ）。手順は [docs/mcp-and-cli.md](docs/mcp-and-cli.md#claude-のカスタムコネクタoauth)。

> SLAM のループクロージャが失敗する件、`review_panel` で claude-aspa1, codex-aspa1, kimi-aspa1 に解かせて相互レビューさせて。workdir は /home/aspa1/aspa-navigation。

のように話しかければ、Claude Code が hub に run を組み立てて実行し、結果は UI に並ぶ。引数・返り値は [docs/mcp-and-cli.md](docs/mcp-and-cli.md)。

## Web UI

`http://<hub>:8765/?token=<HUB_TOKEN>`（操作）／ `?token=<HUB_READ_TOKEN>`（閲覧のみ）。トークンは一度開けばブラウザに保存される。

- **ホーム** — 上部の**フリート**に稼働中エージェント、その下に「いま動いている」ミッションを主役表示。左に**エージェント**（タップで参加者に追加）、右に**新しいミッション**フォーム（① 課題 → ② 誰に頼むか〈✨ おすすめの顔ぶれで自動選定〉→ ③ 進め方）。下に進行中ミッション・**成績**（リーグ表）・**定期ミッション**（⏰ 間隔を決めて自動実行）。
- **ミッション詳細** — フェーズ表示と 3 つの見方: **結論だけ** / **エージェント別（全過程）**（solve / review / synthesize を横並び、ツール呼び出しは折りたたみ）/ **時系列**。SSE でライブ更新。上部に参加者・カテゴリ・レビュー平均・AI 稼働時間・API 実費／Claude 推定額。完了後は**続きを頼む**で追加依頼（対応エージェントは会話を覚えたまま再開）。
- 右上の **🔔** で完了時のブラウザ通知、**☾** でテーマ切替。スマホ通知（ntfy）は [docs/setup.md](docs/setup.md#2-env-リファレンス全キー) の `HUB_NTFY_URL`。

## CLI

```bash
bin/hubctl agents
bin/hubctl panel "課題..." --solvers claude-aspa1,codex-aspa1,kimi-aspa1 --workdir /home/aspa1/aspa-navigation
bin/hubctl parallel "課題..." --agents claude-aspa1,codex-aspa1
bin/hubctl dispatch codex-aspa1 "テストを全部走らせて失敗を要約して" --workdir /home/aspa1/aspa-navigation
bin/hubctl runs / run <run_id> --results / transcript <task_id> / cancel <run_id>
```

`team` / recommend / leaderboard / schedule は MCP・Web UI・HTTP API から（`hubctl` には無い）。

## HTTP API

```
GET  /api/health                                   認証不要
GET  /api/agents      POST /api/agents/heartbeat   POST /api/agents/{name}/delete
GET  /api/projects    POST /api/projects
GET  /api/runs?project=&limit=&parent=             POST /api/runs {recipe, project, title, spec}
GET  /api/runs/{id}   GET /api/runs/{id}/messages?after=   POST /api/runs/{id}/cancel
GET  /api/tasks?run_id=&status=&agent=&project=    POST /api/tasks {agent, prompt, workdir}   (レシピなしの単発)
POST /api/tasks/claim {agents:[..], claimed_by, wait}      ← Runner の long-poll
GET  /api/tasks/{id}  POST /api/tasks/{id}/finish {status, result, error, meta, claimed_by}
POST /api/messages {items:[{task_id, actor, role, content, data}]}
POST /api/artifacts   GET  /api/artifacts/{id}/content
GET  /api/leaderboard GET|POST /api/recommend {prompt, category, k}
GET  /api/schedules   POST /api/schedules   POST /api/schedules/{id}/toggle|run_now|delete
GET  /api/stream?run_id=                           ← SSE (run / task / message / artifact / agent / schedule)
```

認証: `Authorization: Bearer <token>` / `X-Hub-Token` / `?token=`。`HUB_TOKEN` は読み書き、`HUB_READ_TOKEN` は GET と `/api/stream` のみ。
全ルートの入出力と実レスポンス例は [docs/api.md](docs/api.md)。

## ドキュメント

| ドキュメント | 内容 |
|---|---|
| [docs/architecture.md](docs/architecture.md) | 責務分担・データモデル・Task のライフサイクル・用語集 |
| [docs/setup.md](docs/setup.md) | Hub / Runner の導入、`.env` 全キー、systemd / macOS 常駐、複数アカウント、運用、トラブルシュート |
| [docs/agents.md](docs/agents.md) | `runner.json` 全キーとアダプタ種別（claude / codex / api / command / kimi / cursor / grok / webhook / fake）、`fake` での配線確認 |
| [docs/recipes.md](docs/recipes.md) | single / parallel / review_panel / team のフェーズ遷移・spec・失敗条件、auto_angles、リーグ（採点・leaderboard・recommend） |
| [docs/api.md](docs/api.md) | HTTP 全ルートの表と実レスポンス例、認証、SSE イベント |
| [docs/mcp-and-cli.md](docs/mcp-and-cli.md) | MCP 全 12 ツールの引数／返り値、`hubctl` 全サブコマンド |
| [docs/development.md](docs/development.md) | コードマップ、処理の流れ、テスト、拡張手順、規約 |

## テスト

```bash
PYTHONPATH=. python3 -m unittest discover -s tests
```

`fake` アダプタで Hub + Runner + review_panel を HTTP 越しに通す end-to-end テストを含む（localhost への bind が必要）。

## セキュリティ

認証はトークンのみで TLS なし。**Tailscale などの閉じたネットワーク内で使う前提**。`HUB_TOKEN` 未設定で起動すると全 API が無認証になる（起動ログ `auth: OPEN`）。
インターネットに出すのは `POST /mcp` だけにする（Tailscale Funnel のパス指定）。OAuth をオンにする時だけ、発見用の `/.well-known/oauth-…` の 2 つを足す。`HUB_MCP_TOKEN` は `/mcp` 以外では通らないので、漏れたらその 1 行を替えるだけでよい。
Runner の `claude` 種別は既定で `--dangerously-skip-permissions`、`codex` は `workspace-write` sandbox で動く。信頼できる作業ディレクトリでだけ使うこと。

## 旧 agent-bus との関係

[agent-bus](https://github.com/takatronix/agent-bus) の台帳の考え方（project / task / event / artifact / agent）を引き継ぎ、
使えなかった原因だった「タスクを駆動するものがいない」「AI 同士の会話が残らない」を Runner と messages + SSE で埋めたもの。
