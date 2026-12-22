# セットアップガイド

Hub を 1 台、Runner を各マシンに入れて、Claude Code から MCP で使えるようになるまで。運用（更新・バックアップ・データ保持）とトラブルシュートも。

関連: [architecture](architecture.md)（全体像・用語）／[agents](agents.md)（`runner.json` のエージェント定義とアダプタ種別）／[mcp-and-cli](mcp-and-cli.md)（MCP ツールと hubctl）／[development](development.md)（開発用の最小構成）

- [前提](#前提)
- [1. Hub を立てる](#1-hub-を立てる)
- [2. `.env` リファレンス（全キー）](#2-env-リファレンス全キー)
- [3. Runner を入れる](#3-runner-を入れる)
- [4. 常駐化](#4-常駐化)
- [5. 複数アカウント・複数エージェント](#5-複数アカウント複数エージェント)
- [6. Claude Code / CLI から繋ぐ](#6-claude-code--cli-から繋ぐ)
- [7. 運用（更新・バックアップ・データ・通知）](#7-運用更新バックアップデータ通知)
- [8. トラブルシュート](#8-トラブルシュート)

---

## 前提

| 項目 | 内容 |
|---|---|
| Python | 3.9 以上（標準ライブラリのみ。`pip install` 不要）。SQLite は `sqlite3` モジュール同梱のもので可 |
| OS | Linux（x86 / ARM・Jetson 可）、macOS。Windows は未検証 |
| ネットワーク | Hub の TCP 8765 に各 Runner から到達できること。**Tailscale 内で使う前提**（認証はトークンのみで TLS なし） |
| Runner 側の CLI | 動かしたいものだけ: `claude`（Claude Code）、`codex`（Codex CLI）、`kimi`、`cursor-agent`、`grok`（Grok Build）。`api` 種別は CLI 不要（API キーのみ） |
| 配置場所 | **`~/agent-hub`** に clone すること。`deploy/*.service` は `/home/<user>/agent-hub` を決め打ちしている（別の場所に置くなら unit を編集） |

用語（[architecture.md の用語集](architecture.md#4-用語集) と同じ）:
**Hub** = 台帳 + API + UI を持つ常駐プロセス（1 台）。**Runner** = 各マシンで CLI を起動する常駐プロセス。**エージェント** = Runner が名乗る実行主体の名前（`claude-aspa1` など。Hub 全体で一意）。**Run**（UI では「ミッション」）= レシピ 1 回の実行、**Task** = Run の中で 1 エージェントに渡る 1 仕事。

---

## 1. Hub を立てる

```bash
git clone <this repo> ~/agent-hub && cd ~/agent-hub
cp .env.example .env
python3 -c "import secrets;print(secrets.token_urlsafe(24))"   # ×2 回 → HUB_TOKEN / HUB_READ_TOKEN に貼る
$EDITOR .env
bin/hub
# agent-hub listening on http://0.0.0.0:8765  (data: /home/you/.agent-hub, auth: token)
```

起動ログの `auth:` が **`OPEN`** なら `HUB_TOKEN` が読めていない（誰でも書き込める状態）。`.env` の位置と書式を確認する（§2）。

動作確認（別端末 / 別マシンから）:

```bash
curl -s http://<hub>:8765/api/health                                    # 認証不要
curl -s -H "Authorization: Bearer <HUB_TOKEN>" http://<hub>:8765/api/agents
```

ブラウザ: `http://<hub>:8765/?token=<HUB_TOKEN>`。トークンは一度開けば `localStorage` に保存され、以後は `?token=` なしで開ける。
**ミッションを作る・止める・定期登録するには `HUB_TOKEN` で開く**。`HUB_READ_TOKEN` で開くと閲覧はできるが操作は 401 になる（見せるだけの端末用）。

`pip install -e .` すると `hub` / `hub-runner` / `hub-mcp` / `hubctl` がコマンドとして入るが、以降は `bin/*` で説明する（中身は同じ）。

---

## 2. `.env` リファレンス（全キー）

### 読み込みルール

- `bin/hub`, `bin/hub-runner`, `bin/hubctl`, `bin/hub-mcp` はすべて **リポジトリ直下に `cd` してから** `./.env` を読む。`.env` はリポジトリ直下に置く。
- 形式は `KEY=VALUE` の行のみ。`"` `'` で囲ってもよい。**行末コメント不可**（`HUB_HOST=0.0.0.0  # memo` は `# memo` ごと値になる）。コメントは独立行に。
- **`~` / `$HOME` は展開されない**。パスは絶対パスで書く（`HUB_DATA_DIR=~/.agent-hub` と書くとカレントに `~` というディレクトリができる）。
- **既に環境変数にあるキーは上書きしない**（`os.environ.setdefault`）。systemd の `Environment=` や shell の export が優先。
- Runner はさらに `~/.agent-hub/runner.env` も読む（API キー置き場。§3.4）。

### Hub 側（`bin/hub` が読む）

| キー | 既定値 | 説明 |
|---|---|---|
| `HUB_HOST` | `127.0.0.1` | bind アドレス。**他マシンから使うなら `0.0.0.0` か Tailscale IP** を明示。`.env.example` は `0.0.0.0` |
| `HUB_PORT` | `8765` | ポート。`PORT` でも可（`PORT` が優先） |
| `HUB_TOKEN` | なし（= 認証なし） | 書き込みトークン。Runner / hubctl / MCP / UI の操作が使う。未設定だと全リクエストが素通り |
| `HUB_READ_TOKEN` | なし | 閲覧専用トークン。`GET` と `/api/stream` のみ許可。ブラウザで見せるだけの用途 |
| `HUB_MCP_TOKEN` | なし | `POST /mcp`（リモート MCP。Grok など）だけで通る専用トークン。`HUB_TOKEN` でも `/mcp` は通るが、インターネットに出す口はこちらを使う。[mcp-and-cli](mcp-and-cli.md#リモート-mcphttp--grok-など) |
| `HUB_MCP_OAUTH_URL` | なし（オフ） | 外から見た `/mcp` の URL（`https://<node>.<tailnet>.ts.net/mcp`）。書くと `/mcp` の OAuth がオンになり、Claude の「カスタムコネクタ」からつなげる。Bearer の鍵はそのまま通る。`HUB_TOKEN` が無いハブではオンにならない。[mcp-and-cli](mcp-and-cli.md#claude-のカスタムコネクタoauth) |
| `HUB_MCP_MAX_WAIT` | `45` | `POST /mcp` で待つツール（`dispatch` など）を打ち切る秒数。リモートのクライアントが先にあきらめない長さにする |
| `HUB_DATA_DIR` | `~/.agent-hub` | `hub.sqlite3`（+ `-wal` `-shm`）と `artifacts/` の置き場所。変えるなら**絶対パス** |
| `HUB_LOG` | 未設定 | 何か値を入れるとアクセスログを stdout に出す |
| `HUB_NTFY_URL` | 未設定（= 通知しない） | run の完了 / 失敗を [ntfy](https://ntfy.sh) にプッシュするトピック URL（例 `https://ntfy.sh/<秘密のトピック名>`）。§7 |
| `HUB_PUBLIC_URL` | 未設定 | 通知の Click リンクに使う、ブラウザで開ける Hub の URL（MagicDNS の `http://macstudio:8765` など）。MCP も同じキーを見る |

認証の渡し方は 3 通り: `Authorization: Bearer <token>` / `X-Hub-Token: <token>` / `?token=<token>`。詳細は [api.md](api.md#認証)。

### クライアント側（Runner / hubctl / MCP が読む）

| キー | 既定値 | 説明 |
|---|---|---|
| `HUB_URL` | `http://127.0.0.1:8765` | Hub の URL。`.env.example` は `127.0.0.1`（Hub と同じマシン用）。別マシンなら Tailscale IP / MagicDNS 名に。Runner は `runner.json` の `hub` が優先 |
| `HUB_TOKEN` | なし | 書き込みトークン。Runner は `runner.json` の `token` が優先 |
| `HUB_PUBLIC_URL` | `HUB_URL` | MCP ツールが返す run URL の先頭に使う。ブラウザで開ける名前にする |

`hubctl` は `--hub` / `--token` オプションで上書きできる。

---

## 3. Runner を入れる

Runner は「そのマシンで動く CLI を Hub の task キューに繋ぐ」プロセス。CLI が入っているマシンごとに 1 つ動かす（Hub と同じマシンでもよい）。

### 3.1 自動セットアップ（推奨）

```bash
# 対象マシンで
git clone <this repo> ~/agent-hub && cd ~/agent-hub
deploy/install-runner.sh http://<hub-tailscale-ip>:8765 <HUB_TOKEN>
```

`install-runner.sh` がやること:

1. `~/.agent-hub/runner.json` が**無ければ**生成。PATH と `~/.local/bin` から `claude` / `codex` / `kimi` / `cursor-agent` を検出して `claude-<host>` / `codex-<host>` / `kimi-<host>` / `cursor-<host>` を登録し（`claude` は `model: opus`）、配線確認用の `fake-<host>` も足す（`<host>` = `hostname -s`）。既にあれば触らない。**`api` 種別は検出しない**（API キーが要るため）ので、使うなら生成後に手で足す（[agents.md](agents.md)）。
2. systemd があり **パスワードなし sudo が使えれば** `agent-hub-runner@<user>` を enable + start。使えなければ手動起動のコマンドを表示して終わる（rtx4090 のように sudo が無いマシンはこちら）。

生成された `runner.json` を確認・編集（`model` の既定は `opus`。理由は §5）:

```bash
cat ~/.agent-hub/runner.json
```

### 3.2 手動起動

```bash
bin/hub-runner -c ~/.agent-hub/runner.json
# 20:15:01 runner on rtx4090 -> http://100.67.35.127:8765 agents=['claude-rtx4090', 'codex-rtx4090']
```

- `-c` を省略すると `./runner.json` → `~/.agent-hub/runner.json` の順に探す。`runner.json` の `hub` / `token` は環境変数 `HUB_URL` / `HUB_TOKEN` より**優先**。
- `--agent NAME=KIND` はアドホックにエージェントを**追加**する（複数可）。見つかった `runner.json` の agents に足されるのであって置き換えではない。まっさらで試すなら `-c` で空の設定（`{"agents": []}`）を明示する。**本番 Runner が動いているマシンで `-c` 無しに 2 本目を起動しない**（同名エージェントが二重接続し、実行中 task が回収・二重実行される。§8）。
- 起動時に `/api/health` を叩き、繋がらなければそのまま終了する（`URLError` のトレースバックが出る）。
- ログは stderr。Hub 側の Web UI でエージェントが `●`（オンライン）になれば OK。

### 3.3 `runner.json` のトップレベルキー

| キー | 既定値 | 説明 |
|---|---|---|
| `hub` | `$HUB_URL` | Hub の URL |
| `token` | `$HUB_TOKEN` | 書き込みトークン |
| `host` | `hostname -s` | UI に表示されるマシン名。エージェント名とは別 |
| `workdir_root` | なし | task の `workdir` が相対パスのとき、この下に解決する（`~` 展開あり）。絶対パスならそのまま |
| `flush_interval` | `1.0` | transcript を Hub に POST する間隔（秒）。20 件たまっても送る |
| `agents` | `[]` | エージェント定義の配列。**各キー（`kind` / `model` / `env` / `bin` / `args` / `sandbox` / `command` / `api_key_env` …）は [agents.md](agents.md)** |

エージェント名は **Hub 全体で一意**にすること（Hub 側の主キー）。別マシンで同じ名前を名乗ると 2 つの Runner が同じキューを取り合う。`install-runner.sh` がホスト名を後ろに付けるのはそのため。

### 3.4 `~/.agent-hub/runner.env`（API キー置き場）

Runner 起動時に読まれ、子プロセス（CLI）の環境にもそのまま渡る。`api` 種別の `api_key_env` で参照するキーはここに置く。

```bash
cat > ~/.agent-hub/runner.env <<'EOF'
XAI_API_KEY=xai-...
MOONSHOT_API_KEY=sk-...
EOF
chmod 600 ~/.agent-hub/runner.env
```

`.env` と同じ書式・同じ制約（行末コメント不可、既存の環境変数を上書きしない）。

### 3.5 配線確認

```bash
bin/hubctl agents                              # ● fake-rtx4090  fake  rtx4090  idle
bin/hubctl dispatch fake-rtx4090 "ping"        # run が done になり「42 です」が返れば Hub↔Runner は通っている
bin/hubctl dispatch claude-rtx4090 "pwd と日付を答えて" --workdir ~   # 本物の CLI で 1 回
```

本番と分離した環境で `fake` を使って配線を確認する手順は [agents.md](agents.md#fake-で配線を確認する)。実 CLI が失敗するときの切り分けは §8。

---

## 4. 常駐化

### 4.1 Linux (systemd) — Hub

```bash
sudo cp ~/agent-hub/deploy/agent-hub.service /etc/systemd/system/agent-hub@.service
sudo systemctl daemon-reload
sudo systemctl enable --now agent-hub@$USER
journalctl -u agent-hub@$USER -f
```

unit の前提: リポジトリが `/home/<user>/agent-hub`、`.env` がその直下（`EnvironmentFile=` で読む。**ここでも行末コメント不可・`~` 展開なし**）。`Restart=always` / `RestartSec=3`。

### 4.2 Linux (systemd) — Runner

`install-runner.sh` が入れるもの（手動なら同じ手順）:

```bash
sudo cp ~/agent-hub/deploy/agent-hub-runner.service /etc/systemd/system/agent-hub-runner@.service
sudo systemctl daemon-reload
sudo systemctl enable --now agent-hub-runner@$USER
journalctl -u agent-hub-runner@$USER -f
```

- unit の `Environment=PATH=` は `~/.local/bin:~/.npm-global/bin:/usr/local/bin:/usr/bin:/bin`。CLI がそれ以外（nvm, Homebrew on Linux, `~/.cargo/bin` など）にあるなら、drop-in で PATH を足すか、エージェント定義に `"bin": "/full/path/claude"` を書く:
  ```bash
  sudo systemctl edit agent-hub-runner@$USER
  # [Service]
  # Environment=PATH=/home/you/.nvm/versions/node/v22.0.0/bin:/home/you/.local/bin:/usr/local/bin:/usr/bin:/bin
  ```
- Runner を stop / restart すると、実行中の CLI 子プロセスも cgroup ごと止まる（systemd の既定 `KillMode=control-group`）。その task は Hub 側のリーパーが回収する（§8「running のまま止まっている」）。
- **root で動かさない**。`claude --dangerously-skip-permissions` は root では拒否される。
- sudo が無いマシンでは systemd の **user unit**（[deploy/agent-hub-runner.user.service](../deploy/agent-hub-runner.user.service)。置き方はファイル先頭のコメント）か、`tmux` / `screen` / `nohup` で:
  ```bash
  nohup ~/agent-hub/bin/hub-runner -c ~/.agent-hub/runner.json >> ~/.agent-hub/runner.log 2>&1 &
  ```

### 4.3 macOS (launchd)

Hub / Runner とも `launchd` の LaunchAgent にする（GUI ログインしているユーザーで動く。Keychain 経由の CLI 認証もそのまま使える）。launchd は shell の profile を読まないので **PATH を明示**する。

`~/Library/LaunchAgents/jp.percus.agent-hub.runner.plist`（`/Users/you` は自分のホームに）:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>jp.percus.agent-hub.runner</string>
  <key>ProgramArguments</key><array>
    <string>/Users/you/agent-hub/bin/hub-runner</string>
    <string>-c</string><string>/Users/you/.agent-hub/runner.json</string>
  </array>
  <key>WorkingDirectory</key><string>/Users/you/agent-hub</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/Users/you/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/Users/you/.agent-hub/runner.log</string>
  <key>StandardErrorPath</key><string>/Users/you/.agent-hub/runner.log</string>
</dict></plist>
```

Hub 用は `Label` を `jp.percus.agent-hub`、`ProgramArguments` を `bin/hub` だけにし、`WorkingDirectory` をリポジトリ直下（`.env` が読める場所）にする。

```bash
launchctl load -w ~/Library/LaunchAgents/jp.percus.agent-hub.runner.plist     # 登録 + 起動
launchctl list | grep agent-hub
launchctl unload ~/Library/LaunchAgents/jp.percus.agent-hub.runner.plist      # 停止
tail -f ~/.agent-hub/runner.log
```

`runner.json` を変えたら unload → load で再起動。手軽さ優先なら `tmux` でも十分（ただし再ログインで消える）。

---

## 5. 複数アカウント・複数エージェント

### 同じマシンで Claude アカウントを複数使う

`CLAUDE_CONFIG_DIR` を変えたエージェントを並べるだけ。アカウントごとに一度ログインしておく:

```bash
CLAUDE_CONFIG_DIR=~/.claude-b claude          # 対話が開いたら /login → ブラウザで認証 → /exit
CLAUDE_CONFIG_DIR=~/.claude-b claude -p "hi"  # 非対話で答えが返れば OK
```

```json
{"name": "claude-mac",   "kind": "claude", "env": {"CLAUDE_CONFIG_DIR": "~/.claude"},   "model": "opus"},
{"name": "claude-mac-b", "kind": "claude", "env": {"CLAUDE_CONFIG_DIR": "~/.claude-b"}, "model": "opus"}
```

`env` の値は `~` と `$VAR` が展開される。Codex は `CODEX_HOME`（`~/.codex` の代わり）を同様に `env` で切り替える。

### 既定モデルは `opus`

`claude` 種別の `model` は **`opus` にしておく**。アカウント既定が Fable のままだと Max の利用枠を急速に消費する。run ごとに UI / MCP の `models` / `model` で `fable` に上げられる。Max / Pro ログインなら API 課金は発生せず、UI の `$` は推定値。`api` 種別は `price_in` / `price_out`（USD / 1M tokens）を書くと実費が出る。

### 並列度

**1 エージェント = 同時 1 task**。同じ CLI を同時に 2 本走らせたいなら名前を変えて 2 つ定義する（同じ `CLAUDE_CONFIG_DIR` でよい）。`review_panel` で solver 3 人 + reviewer 3 人を同じエージェントに集中させると直列になる。

### 複数マシン

各マシンで §3 を繰り返す。エージェント名の衝突だけ注意（`<kind>-<host>` 命名を推奨）。`workdir` は task を**実行するマシンのパス**なので、マシンごとに置き場所が違うなら `workdir_root` で吸収する。

---

## 6. Claude Code / CLI から繋ぐ

ツール一覧・引数・`hubctl` サブコマンドは [mcp-and-cli.md](mcp-and-cli.md)。ここでは導入だけ。

```bash
claude mcp add --scope user agent-hub \
  -e HUB_URL=http://<hub>:8765 -e HUB_TOKEN=<HUB_TOKEN> -e HUB_PUBLIC_URL=http://<hub>:8765 \
  -- ~/agent-hub/bin/hub-mcp
```

または `~/.claude.json` / プロジェクトの `.mcp.json` に [examples/claude-code-mcp.json](../examples/claude-code-mcp.json) の内容を追加（`command` は `bin/hub-mcp` の絶対パス、`HUB_URL` は自分の Hub に直す）。MCP サーバはリポジトリ直下の `.env` も読むので、そこに `HUB_URL` / `HUB_TOKEN` を書いておけば `-e` は不要。

`hubctl` は `.env` の `HUB_URL` / `HUB_TOKEN` をそのまま使う: `bin/hubctl agents`。

Grok のようにリモート MCP（HTTPS の URL）しか受け付けないクライアントは、Hub 本体の `POST /mcp` に `HUB_MCP_TOKEN` でつなぐ。公開のしかたと Grok の入力欄は [mcp-and-cli §リモート MCP](mcp-and-cli.md#リモート-mcphttp--grok-など)。

---

## 7. 運用（更新・バックアップ・データ・通知）

### データの置き場所（Hub 側 `HUB_DATA_DIR`、既定 `~/.agent-hub`）

| パス | 内容 |
|---|---|
| `hub.sqlite3` (+ `-wal`, `-shm`) | 台帳（projects / agents / runs / tasks / messages / artifacts / schedules）。WAL モード |
| `artifacts/` | artifact の本体ファイル（`<art_id>_<name>`） |
| `runner.json`, `runner.env` | Runner の設定（同じディレクトリを Runner 側でも使う） |

### 保持期間

**完了（done / failed / cancelled）から 14 日経った run の messages（transcript）は、Hub が日次で自動削除する**（`store.prune_old`）。run / task の `result` / `summary` / artifact は残るので、結論は消えない。全過程を長期保存したい run は `hubctl transcript <task_id>` や `GET /api/runs/{id}/messages` で 14 日以内に書き出す。

### バックアップ

```bash
sqlite3 ~/.agent-hub/hub.sqlite3 ".backup /path/hub-$(date +%F).sqlite3"   # 稼働中でも安全
rsync -a ~/.agent-hub/artifacts/ /path/artifacts/
```

`cp hub.sqlite3` だけだと WAL 未反映分が落ちる。

### 更新

```bash
cd ~/agent-hub && git pull
sudo systemctl restart agent-hub@$USER            # Hub（Mac: launchctl unload/load）
sudo systemctl restart agent-hub-runner@$USER     # 各 Runner
```

スキーマは起動時の `CREATE TABLE IF NOT EXISTS` のみ（マイグレーション機構なし）。列追加を伴う更新は [development.md](development.md#スキーマを変える) を参照。Hub 再起動中の Runner は claim を 5 秒おきにリトライし、完了報告は最大約 10 分リトライするので、短い再起動で task は失われない。

### スマホ通知（ntfy）

`.env` に `HUB_NTFY_URL=https://ntfy.sh/<推測されにくいトピック名>` を書いて Hub を再起動すると、run が done / failed になった瞬間に 1 回だけプッシュする。`HUB_PUBLIC_URL` を書いておくと通知タップで run が開く。run ごとの方針は `spec.notify`（`always` 既定 / `on_failure` / `on_report`）。定期ミッションの既定は `on_report` = 結果の末尾に `{"notify": true}` と書かれた回だけ通知（「重要なときだけ知らせて」用）。ブラウザ通知は UI 右上の 🔔。

### 定期ミッション

UI のフォームで「⏰ 定期実行」を ON にするか `POST /api/schedules`。間隔は UI では 30 分 / 1 時間 / 6 時間 / 毎日、API は任意の秒数。Hub が 30 秒ごとに点検し、遅延分はまとめて 1 回に coalesce、前回の run がまだ実行中ならその回はスキップ。一覧・ON/OFF・今すぐ実行・削除はホーム下部の「定期ミッション」。

### ログ

- Hub: stdout（`journalctl -u agent-hub@$USER`）。`HUB_LOG=1` でアクセスログ。リーパー・スケジューラの動きは run の transcript に `hub` / `system` メッセージとして残る。
- Runner: stderr（`journalctl -u agent-hub-runner@$USER`）。1 行 = 1 イベント（claim / 開始 / 終了 / 失敗）。
- CLI 自体の stderr は transcript の `stderr` ロールとして Hub に保存される（UI の「エージェント別（全過程）」タブ、`hubctl transcript <task_id>`）。

---

## 8. トラブルシュート

| 症状 | 原因 / 対処 |
|---|---|
| Hub 起動ログが `auth: OPEN` | `.env` が読めていない。リポジトリ直下にあるか、`HUB_TOKEN=` に行末コメントが無いか |
| `hub 401 on GET /api/...: unauthorized` | トークン不一致。`HUB_READ_TOKEN` で POST していないか（読み取り専用）。Runner / hubctl / MCP は `HUB_TOKEN` |
| UI でミッションを開始すると 401 | `?token=<HUB_READ_TOKEN>` で開いている。`?token=<HUB_TOKEN>` で開き直す |
| 他マシンから `Connection refused` | `HUB_HOST` が既定の `127.0.0.1`。`0.0.0.0` にして再起動。Tailscale が両側で up か（`tailscale status`）。ufw なら `ufw allow in on tailscale0 to any port 8765` |
| `socket.gaierror` / `Name or service not known` で Hub が起動しない | `HUB_HOST` に行末コメントが混ざっている（`.env` を独立行コメントに直す） |
| カレントディレクトリに `~` というディレクトリができた | `HUB_DATA_DIR=~/...` と書いた。絶対パスにする（既定のままなら行を消す） |
| `OSError: [Errno 98] Address already in use` | 前の Hub が生きている。`ss -ltnp \| grep 8765` |
| Runner が起動直後に落ちる（`URLError`） | `runner.json` の `hub` / `token` が違う、または Hub に到達できない。`curl <hub>/api/health` で切り分け |
| UI でエージェントが `○`（オフライン） | Runner が動いていない、または heartbeat が届いていない（90 秒以内に heartbeat が無いとオフライン扱い）。Runner のログに `heartbeat failed` が無いか |
| `claim failed: ...; retrying in 5s` が続く | Hub が落ちている / 再起動中。Hub 復帰で自動復旧 |
| task が `failed: runner crash: [Errno 2] No such file or directory: 'claude'` | Runner から CLI が見えない。systemd の `PATH`（§4.2）か `"bin": "/full/path"` |
| task が `failed: agent produced no final answer` | CLI が何も出力せず終了。ほぼ認証切れ・未ログイン（その `CLAUDE_CONFIG_DIR` で `claude -p "hi"` を手で試す）か、CLI のバージョン差で出力形式が変わった。transcript の `stderr` を見る |
| task が `failed: exit code N` | CLI が異常終了。transcript の `stderr` に理由。Claude を root で `--dangerously-skip-permissions` している / codex の sandbox で書けない / モデル名が無効 など |
| task が `failed: runner crash: api adapter: no API key` | `api_key_env` のキーが `~/.agent-hub/runner.env` に無い（Runner 再起動が必要） |
| Runner ログに `workdir missing, using home` | 指定 `workdir` が**そのマシンに**無い。`workdir` は実行マシンのパス。`workdir_root` で調整 |
| task が `running` のまま止まっている | Runner が落ちた／再起動した。Hub のリーパーが 60 秒ごとに点検し、開始から 120 秒以上経った task を、(a) エージェントが idle で別のことをしている、または (b) 600 秒以上 heartbeat 無し、なら `queued` に戻す（1 回目）。2 回目は `failed: lost twice`。transcript に「タスクを回収」が残る |
| キャンセルしても CLI が動き続ける | Runner は task 状態を 10 秒ごとに見て kill する。最大 10 秒待つ。それでも残るなら Runner 再起動 |
| 同じ task を 2 台が同時に実行した / 実行中の task が突然 `queued` に戻った（transcript に「タスクを回収: agent idle without this task」） | エージェント名の重複。同じ名前を名乗る Runner がもう 1 本つながり、その idle heartbeat を見たリーパーが走行中 task を回収した。よくある原因は、同じマシンで `-c` 無しに 2 本目の Runner（テスト用）を起動して `~/.agent-hub/runner.json` を拾ったケース。余分な Runner を止め、名前を一意に（§3.3） |
| 定期ミッションが起動しない | `enabled` が OFF、または前回の run がまだ `running`（その回はスキップされ、前回 run の transcript にその旨が残る）。`GET /api/schedules` の `next_at` を確認 |
| ntfy 通知が来ない | `HUB_NTFY_URL` 未設定 / Hub 未再起動。`on_report` の schedule は結果末尾に `{"notify": true}` が無いと送らない。通知の失敗は握りつぶされる（Hub は止まらない）ので、`curl -d test <HUB_NTFY_URL>` でトピック自体を確認 |
| Claude Code のセッション内から Runner を起動したら CLI が拒否する | Runner は子プロセスの `CLAUDECODE` 環境変数を外して起動するので通常は問題ない。それでも駄目なら別端末から起動 |
| UI がライブ更新されない（右上が `reconnecting`） | SSE (`/api/stream`) が切れている。リバースプロキシ経由なら buffering を切る（nginx: `proxy_buffering off`）。直結なら Hub 再起動 |
| UI で `?token=` 付けても 401 | `HUB_READ_TOKEN` に行末コメントが混ざっている。`localStorage` に古いトークンが残っている場合は `?token=` を付け直す |
| 古い run の transcript が空 | 完了から 14 日で messages は自動削除される（§7 保持期間）。結果・summary は残っている |
| Max の利用枠がすぐ尽きる | `model` が未設定でアカウント既定（Fable）になっている。`runner.json` で `"model": "opus"` |
| Jetson / 古い Ubuntu で `SyntaxError` | Python 3.8 以下。3.9 以上を入れて `python3` が指すようにする（`bin/*` は `python3` 決め打ち） |

さらに深く追うときは [development.md](development.md#ローカルで最小構成を動かす) の「ローカルで最小構成を動かす」と `HUB_LOG=1`。
