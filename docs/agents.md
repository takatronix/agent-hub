# エージェントと `runner.json`

Runner が読む `runner.json` の全キーと、アダプタ種別（`kind`）ごとの起動コマンド・対応キー・制約のリファレンス。

関連: [setup](setup.md)（導入・常駐化・複数アカウント）／[architecture](architecture.md)（用語・Task のライフサイクル）／[recipes](recipes.md)（エージェントの使われ方）

Runner は各マシンで常駐し、Hub から自分宛の task を long-poll で取得して、設定されたアダプタを起動する。標準出力は `assistant` / `thinking` / `tool_use` / `tool_result` / `result` などのメッセージへ正規化され、Hub に逐次保存される。

**1 つのエージェント定義につきワーカースレッドは 1 本、同時に処理する task は 1 件。** 同じ CLI を並列実行したい場合は、異なる `name` で複数のエージェントを定義する。

- [設定ファイルの選択と優先順位](#設定ファイルの選択と優先順位)
- [`runner.json` トップレベルの全キー](#runnerjson-トップレベルの全キー)
- [エージェント共通キー](#エージェント共通キー)
- [アダプタ一覧](#アダプタ一覧) — [claude](#claude) / [codex](#codex) / [api](#api) / [command](#command) / [kimi](#kimi) / [cursor](#cursor) / [fake](#fake)
- [fake で配線を確認する](#fake-で配線を確認する)
- [実行結果と失敗判定](#実行結果と失敗判定)
- [`examples/runner.json` の方針](#examplesrunnerjson-の方針)

---

## 設定ファイルの選択と優先順位

Runner は起動時に、最初に見つかった設定ファイルを 1 つだけ読む。

1. `hub-runner -c PATH` / `hub-runner --config PATH` で指定したファイル
2. カレントディレクトリの `runner.json`
3. `~/.agent-hub/runner.json`

環境変数は「起動プロセスの環境」→ カレントディレクトリの `.env` → `~/.agent-hub/runner.env` の順で補完され、先に設定済みの値は後から上書きされない。JSON の `hub` と `token` があれば環境変数より JSON が優先される。

最小構成:

```json
{
  "hub": "http://127.0.0.1:8765",
  "token": "change-me-write-token",
  "agents": [
    {"name": "fake-local", "kind": "fake"}
  ]
}
```

```bash
bin/hub-runner -c /path/to/runner.json
```

設定ファイルを作らず一時的に追加する場合は、`--agent NAME=KIND` を繰り返し指定できる。`KIND` を省略した場合は `claude`。**これは見つかった JSON の `agents` に追記される**（置き換えではない）ので、本番 Runner が入っているマシンでは必ず `-c` で別の設定を明示する（同名エージェントの二重接続を防ぐ。[setup §8](setup.md#8-トラブルシュート)）。

```bash
HUB_URL=http://127.0.0.1:8765 HUB_TOKEN=change-me-write-token \
  bin/hub-runner --agent fake-a=fake --agent fake-b=fake
```

`deploy/install-runner.sh` は `claude` / `codex` / `kimi` / `cursor-agent` を検出して `~/.agent-hub/runner.json` を自動生成する（`api` 種別は手で足す）。手順は [setup §3](setup.md#3-runner-を入れる)。

## `runner.json` トップレベルの全キー

| キー | 型 | 既定値 | 説明 |
|---|---|---|---|
| `hub` | string | `$HUB_URL`、未設定なら `http://127.0.0.1:8765` | Hub のベース URL。末尾の `/` はクライアント側で除去される |
| `token` | string / null | `$HUB_TOKEN` | Hub の書き込みトークン。Runner は heartbeat / claim / message / finish を POST するため、閲覧専用トークンでは動かない。Hub が認証なしなら省略可 |
| `host` | string | ホスト名の最初の `.` より前 | Hub 上に表示され、`claimed_by` の `agent@host` に使われる Runner の識別名 |
| `agents` | array | `[]` | エージェント定義の配列。JSON と `--agent` の両方を合わせても空なら起動エラー |
| `workdir_root` | string / null | null | task の `workdir` が相対パスだった場合に結合するルート。`~` を展開する |
| `flush_interval` | number | `1.0` | メッセージを Hub へ送る目安の秒数。20 件たまった場合も送信する。バックグラウンドタイマーではないため、アダプタから新しいメッセージが来ない間はこの時間を超えることがある |

未知のトップレベルキーは無視される。JSON 自体にはコメントを書けない。

### `workdir` の解決

`workdir` は `runner.json` ではなく、Hub に投入する task ごとの値（**実行する Runner マシン上のパス**）。

- `~` を展開する
- 絶対パスならそのまま使う
- 相対パスかつ `workdir_root` があれば、その下のパスとして使う
- 相対パスかつ `workdir_root` がなければ、Runner のプロセス作業ディレクトリからの相対パスとして扱う
- 解決先がディレクトリでなければ `workdir` を破棄し、サブプロセスは Runner 自身の作業ディレクトリ（`bin/hub-runner` ならリポジトリ直下）で起動する。Runner のログには `workdir missing, using home` と出る

## エージェント共通キー

| キー | 型 | 既定値 | 対象・説明 |
|---|---|---|---|
| `name` | string | なし（必須） | Hub 上の一意な宛先名。Runner は起動時に検証しないため、**Hub 全体で重複させない** |
| `kind` | string | `command` | `claude` / `codex` / `api` / `command` / `kimi` / `cursor` / `fake` のいずれか。未知の値は task 実行時に失敗する |
| `description` | string | なし | heartbeat の `meta` に載る、人向けの説明。実行内容には影響しない |
| `model` | string | アダプタ依存 | `claude` / `codex` / `api` / `kimi` / `cursor` のモデル指定。heartbeat の `meta` にも載り、UI の配役プロフィールに使われる。`codex` は未指定でも `~/.codex/config.toml` の既定モデルを検出して `meta.model` に載せる（`meta.model_source: "cli-config"`） |
| `env` | object<string,string> | `{}` | `claude` / `codex` / `command` / `kimi` / `cursor` のサブプロセスへ追加する環境変数。値の `$VAR` と `~` を展開する。`api` はこのキーを使わない |
| `bin` | string | アダプタ依存 | `claude` / `codex` / `kimi` / `cursor` が起動する実行ファイル（PATH に無いときはフルパス） |
| `args` | array<string> | `[]` | 上記 4 種の専用 CLI アダプタで、Runner が生成した引数の後ろへ追加する引数。`command` では `command` 配列に直接書く |

task の `meta.model`（run の `spec.models[agent]`、UI / MCP の `model` 指定）があると、エージェント定義の `model` をその task だけ上書きする。`meta.resume_session` は `resume` として渡されるが、これを CLI 引数に反映するのは `claude` だけ。

## アダプタ一覧

| `kind` | 実行対象 | プロンプトの渡し方 | 出力 |
|---|---|---|---|
| `claude` | Claude Code CLI | stdin | Claude の `stream-json` |
| `codex` | Codex CLI | stdin | `codex exec --json` の JSONL |
| `api` | OpenAI 互換 Chat Completions API | HTTP request | SSE の text / reasoning / usage |
| `command` | 任意コマンド | stdin または `{prompt}` | プレーンテキストまたは JSONL |
| `kimi` | Kimi Code CLI | stdin | Kimi の `stream-json` |
| `cursor` | Cursor Agent CLI | 末尾の引数 | Claude 互換の `stream-json` |
| `fake` | Runner 内蔵 | メモリ内 | 固定のデモ用イベント |

エージェントの「個性」（配役・分担プロンプトに載る一言）は `recipes.py` の `TRAITS` に `kind` ごとに定義されている。`api` 系は「ファイル・コマンドは使えない。別ベンダーの視点・懐疑・外部知識で貢献」と扱われる。

### `claude`

実行形。プロンプトは stdin へ送られる。

```text
claude -p --verbose --output-format stream-json
  [--resume SESSION] [--model MODEL] [--permission-mode MODE]
  [--dangerously-skip-permissions] [ARGS...]
```

| キー | 型 | 既定値 | 説明 |
|---|---|---|---|
| `bin` | string | `claude` | CLI のパスまたはコマンド名 |
| `model` | string | CLI の既定値 | `--model`。**`opus` にしておくこと**（下記） |
| `resume` | string | なし | `--resume` に渡すセッション ID。通常は task の `meta.resume_session` から設定される |
| `permission_mode` | string | なし | `--permission-mode` |
| `skip_permissions` | boolean | `true` | true のとき `--dangerously-skip-permissions` を付ける。信頼できる作業ディレクトリだけで使う。root では拒否される |
| `args` | array<string> | `[]` | 生成済みオプションの後ろに追加 |
| `env` | object | `{}` | CLI 用の環境変数。複数アカウントは `CLAUDE_CONFIG_DIR` をエージェントごとに変える。Runner 自身が Claude Code 内で起動されていてもネスト実行できるよう `CLAUDECODE` は削除される |

> **既定モデルは `opus` にする。** アカウント既定が Fable のままだと Max の利用枠を急速に消費する。run ごとに UI / MCP の `models` / `model` で `fable` に上げられる。Max / Pro ログインなら API 課金は発生せず、UI の `$` 表示は `total_cost_usd` からの推定値。

```json
{
  "name": "claude-account-a",
  "kind": "claude",
  "description": "Claude Code account A",
  "model": "opus",
  "skip_permissions": true,
  "env": {"CLAUDE_CONFIG_DIR": "~/.claude-account-a"}
}
```

### `codex`

実行形。プロンプトは stdin へ送られる。

```text
codex exec --json --skip-git-repo-check
  [--model MODEL] [-c model_reasoning_effort="EFFORT"] [--sandbox SANDBOX]
  [--dangerously-bypass-approvals-and-sandbox] [ARGS...]
```

| キー | 型 | 既定値 | 説明 |
|---|---|---|---|
| `bin` | string | `codex` | CLI のパスまたはコマンド名 |
| `model` | string | CLI の既定値（`~/.codex/config.toml` の `model`） | `--model`。`gpt-6-astra` / `gpt-5.6-sol` など。**`モデル@effort`**（例 `gpt-6-astra@ultra`）と書くと reasoning effort も同時に指定できる。run ごとの上書き（UI / MCP の `models`）も同じ書式 |
| `reasoning_effort` | string | CLI の既定値 | `-c model_reasoning_effort="…"`。`minimal` / `low` / `medium` / `high` / `xhigh` / `ultra`。`model` に `@effort` が付いていればそちらが優先 |
| `sandbox` | string / false / null | `workspace-write` | truthy な値なら `--sandbox VALUE` を付ける。空文字・false・null なら `--sandbox` 自体を省略 |
| `bypass_sandbox` | boolean | `false` | true のとき `--dangerously-bypass-approvals-and-sandbox` を付ける |
| `args` | array<string> | `[]` | 生成済みオプションの後ろに追加 |
| `env` | object | `{}` | CLI 用の環境変数。複数アカウントは `CODEX_HOME` で切り替える（既定モデルの検出もその `config.toml` を見る） |

```json
{
  "name": "codex-local",
  "kind": "codex",
  "model": "gpt-6-astra",
  "reasoning_effort": "ultra",
  "sandbox": "workspace-write",
  "bypass_sandbox": false
}
```

> **GPT-6 Astra（`gpt-6-astra`）は codex-cli 0.153 以降が必要。** 0.146 / 0.149 では API が `The 'gpt-6-astra' model requires a newer version of Codex` を返して失敗する（2026-09-10 確認、0.153.4 で動作）。Runner のマシンで `codex update`（Homebrew cask なら `brew upgrade --cask codex`）してから使う。`model` を書かないと各マシンの `~/.codex/config.toml` の既定に従うので、マシンごとにモデルが揃わない。揃えたいなら `runner.json` に明示する。

### `api`

OpenAI 互換の `POST {base_url}/chat/completions` を `stream: true` で呼び出す（Grok = api.x.ai、Kimi = api.moonshot.ai、Gemini、DeepSeek …）。CLI と違い、ファイル参照やツール実行はできないが「解く・レビューする」役には十分。task に `workdir` がある場合は、そのパスとファイルアクセス不可である旨をユーザープロンプトの先頭へ付記する。

| キー | 型 | 既定値 | 説明 |
|---|---|---|---|
| `base_url` | string | `https://api.openai.com/v1` | OpenAI 互換 API のベース URL。末尾の `/` は除去 |
| `model` | string | `gpt-4o` | request body の `model` |
| `api_key` | string | なし | Bearer token を直接指定。設定ファイルへ秘密を置くため、通常は非推奨 |
| `api_key_env` | string | `OPENAI_API_KEY` | `api_key` がない場合に読む環境変数名。値は Runner プロセスの環境または `~/.agent-hub/runner.env` に置く（[setup §3.4](setup.md#34-agent-hubrunnerenvapi-キー置き場)）。agent の `env` からは読まない |
| `system` | string | 内蔵のレビュー担当向けプロンプト | system message 全文を置き換える |
| `temperature` | number / null | null | null 以外なら request body に追加する。0 も有効 |
| `max_tokens` | integer / null | null | truthy な値なら request body に追加する |
| `extra_body` | object | `{}` | 最後に request body へマージするプロバイダ固有フィールド。既存フィールドと同名なら上書き |
| `timeout` | number | `600` | HTTP 応答のタイムアウト秒 |
| `price_in` | number | `0` | 入力 100 万 token 当たりの USD。usage の概算費用に使う |
| `price_out` | number | `0` | 出力 100 万 token 当たりの USD。usage の概算費用に使う |

`price_in` / `price_out` の少なくとも一方を設定すると費用を計算し、UI の「API 実費」に出る。API usage に `cost_in_usd_ticks`（xAI）が含まれていれば、単価からの概算よりその実額を優先する（1 tick = `1e-10 USD`）。

```json
{
  "name": "grok-reviewer",
  "kind": "api",
  "base_url": "https://api.x.ai/v1",
  "model": "grok-4.6",
  "api_key_env": "XAI_API_KEY",
  "temperature": 0.2,
  "timeout": 600,
  "price_in": 2.0,
  "price_out": 6.0
}
```

### `webhook`

外部の bot に HTTP で仕事を渡す。相手は受付だけを即返し、終わったら MCP ツール `submit_result`（`POST /mcp`）で答えを返す。プロンプトは外部サービスへ送られる。

| キー | 型 | 既定値 | 説明 |
|---|---|---|---|
| `url` | string | なし（必須） | Webhook の URL。`{"task_id","prompt","instructions"}` を POST する |
| `secret_env` | string | `WEBHOOK_SECRET` | `Authorization: Bearer` に使う秘密の値の環境変数名。値は `~/.agent-hub/runner.env` に置く |
| `timeout` | number | `1800` | 答えを待つ秒数。過ぎると failed になり、遅れて届いた答えは記録しない |

`submit_result` で終わらせられるのは、種別が `webhook` のエージェントの実行中の task だけ。

### `command`

任意の CLI をつなぐ汎用アダプタ。専用アダプタを書く前に、まずこれで試す。

| キー | 型 | 既定値 | 説明 |
|---|---|---|---|
| `command` | array<string> | なし（必須） | argv の配列。シェルを介さず直接実行する。各要素中の `{prompt}` をプロンプト全文で置換する |
| `stdin` | boolean | `true` | `command` に `{prompt}` がない場合だけ有効。true ならプロンプトを stdin へ送り、false なら stdin を閉じる |
| `jsonl` | boolean | `false` | false なら stdout を行単位の `assistant` として扱い、stdout 全体が最終回答。true なら各行を JSON として解釈する |
| `env` | object | `{}` | コマンド用の環境変数 |

`jsonl: true` では `text` / `content` / `message` / `result` / `output` / `delta` の順に文字列を探索する。イベントの `type` または `role` に `tool`、`result` / `final`、`thinking` / `reasoning` が含まれる場合、それぞれ対応する Hub の role に変換する。JSON でない行は通常の `assistant` テキストとして残る。

```json
{
  "name": "local-agent",
  "kind": "command",
  "command": ["my-agent", "--output", "jsonl"],
  "stdin": true,
  "jsonl": true,
  "env": {"MY_AGENT_PROFILE": "reviewer"}
}
```

プロンプトを引数でしか受け取れない CLI では次のようにする。この場合 `stdin` の値にかかわらず stdin は送信されない。

```json
{
  "name": "argv-agent",
  "kind": "command",
  "command": ["my-agent", "--prompt", "{prompt}"],
  "jsonl": false
}
```

### `kimi`

Kimi Code CLI 専用アダプタ。プロンプトは slash command と誤認されないよう stdin へ送られる。

```text
kimi --print --output-format stream-json
  [-m MODEL] [--no-thinking] [-w WORKDIR] [ARGS...] --input-format text
```

| キー | 型 | 既定値 | 説明 |
|---|---|---|---|
| `bin` | string | `kimi` | CLI のパスまたはコマンド名 |
| `model` | string | CLI の既定値 | `-m` |
| `thinking` | boolean | `true` 相当 | false のときだけ `--no-thinking` を付ける |
| `args` | array<string> | `[]` | `--input-format text` の前に追加 |
| `env` | object | `{}` | CLI 用の環境変数 |

```json
{
  "name": "kimi-local",
  "kind": "kimi",
  "model": "kimi-code/k3",
  "thinking": true
}
```

### `cursor`

Cursor Agent CLI 専用アダプタ（`command` + `jsonl` で繋ぐ必要はない）。

```text
cursor-agent -p --output-format stream-json
  [--model MODEL] [--force] [ARGS...] PROMPT
```

| キー | 型 | 既定値 | 説明 |
|---|---|---|---|
| `bin` | string | `cursor-agent` | CLI のパスまたはコマンド名 |
| `model` | string | CLI の既定値 | `--model` |
| `force` | boolean | `true` | true のとき `--force` を付ける |
| `args` | array<string> | `[]` | プロンプト引数の直前へ追加 |
| `env` | object | `{}` | CLI 用の環境変数 |

```json
{
  "name": "cursor-local",
  "kind": "cursor",
  "force": true
}
```

### `fake`

外部 CLI・API キー・ネットワークを使わない内蔵アダプタ。Hub → Runner → transcript → finish の配線確認とデモに使う。固定で `system` / `thinking` / `tool_use` / `tool_result` / `result` を生成し、exit code 0 で終了する。

| キー | 型 | 既定値 | 説明 |
|---|---|---|---|
| `delay` | number | `0.05` | 開始後と結果生成前に待つ秒数 |

`name` は共通キーだが、fake の出力本文にも使われる。プロンプト先頭に「レビュー」または `review` があればレビュー形式（スコア 7/10）、「最終回答」があれば統合回答形式、それ以外は通常回答形式（`## 結論` に「42 です」）を返すので、`review_panel` / `team` の全フェーズが数秒で流れる。`recommend` の候補からは除外される。

```json
{"name": "fake-local", "kind": "fake", "delay": 0.05}
```

## fake で配線を確認する

本番データと分けて、ローカルの 3 ターミナルで確認する手順。空いているポートとして `8876` を使う。

### 1. Hub を起動

```bash
cd ~/agent-hub
SMOKE_DATA="$(mktemp -d)"
HUB_HOST=127.0.0.1 HUB_PORT=8876 HUB_TOKEN=smoke-write HUB_READ_TOKEN=smoke-read HUB_DATA_DIR="$SMOKE_DATA" bin/hub
```

`agent-hub listening on http://127.0.0.1:8876` と表示されたままにする（環境変数は `.env` より優先される）。

### 2. fake Runner を起動

別ターミナルで一時設定を作る（**`-c` を必ず付ける**）。

```bash
cd ~/agent-hub
FAKE_RUNNER_CONFIG="$(mktemp)"
cat >"$FAKE_RUNNER_CONFIG" <<'JSON'
{
  "hub": "http://127.0.0.1:8876",
  "token": "smoke-write",
  "host": "smoke-host",
  "flush_interval": 0.05,
  "agents": [
    {"name": "fake-smoke", "kind": "fake", "delay": 0.01}
  ]
}
JSON
bin/hub-runner -c "$FAKE_RUNNER_CONFIG"
```

次のような起動ログが出れば heartbeat と claim の待機が始まっている。

```text
runner on smoke-host -> http://127.0.0.1:8876 agents=['fake-smoke']
```

### 3. エージェント確認と単発実行

さらに別のターミナルで:

```bash
cd ~/agent-hub
bin/hubctl --hub http://127.0.0.1:8876 --token smoke-write agents
bin/hubctl --hub http://127.0.0.1:8876 --token smoke-write dispatch fake-smoke "配線確認: 6 * 7 は？" --project smoke
```

成功時は `agents` に `● fake-smoke fake smoke-host idle`（または `busy`）が表示され、dispatch は `done` になって `fake-smoke の回答です` と `42` を含む結果を返す。Runner 側には task の claim と `finished exit=0` が出る。

ブラウザで `http://127.0.0.1:8876/?token=smoke-read` を開くと、run と `system` / `thinking` / `tool_use` / `tool_result` / `result` の transcript を確認できる。終了は Hub と Runner の各ターミナルで `Ctrl-C`。

実 CLI を混ぜるなら一時設定に `{"name": "claude-smoke", "kind": "claude", "model": "opus"}` を足す（名前は本番と被らないものに）。実 CLI が失敗するときの切り分けは [setup §8](setup.md#8-トラブルシュート)。

## 実行結果と失敗判定

Runner は終了時に task の `meta` へ `exit_code` / `session_id` / `usage` / `duration_s` / `host` / `kind` を保存する。

- アダプタが例外を送出した場合は `runner crash: ...` で failed
- final answer がなく、exit code が非 0 なら `exit code N` で failed
- final answer がなく、exit code が 0 または不明なら `agent produced no final answer` で failed
- final answer があれば、exit code が非 0 でも done
- Hub 側で task が `running` 以外になると、Runner は最大約 10 秒後にキャンセルを検出し、起動済みサブプロセスを kill する（finish は送らない）

メッセージ送信が一時的に失敗した場合、そのバッチは再送されない。一方、finish は Hub 再起動を想定して最大 60 回・約 10 分間再試行する。

## `examples/runner.json` の方針

[examples/runner.json](../examples/runner.json) は JSON としてそのまま読み込める形を保ち、7 種のアダプタをすべて例示している（`.gitignore` の `runner.json` 規則から `!examples/runner.json` で除外して追跡）。導入時は次を変更する。

- `hub` / `token` / `host` を実環境に合わせる（`install-runner.sh` を使えば自動）
- 存在しない CLI のエージェント定義を削除する
- `workdir_root` を Runner マシン上のリポジトリ親ディレクトリへ合わせる
- API キーは JSON に書かず、`~/.agent-hub/runner.env` またはサービスの環境変数へ設定する
- `skip_permissions` / `bypass_sandbox` は、Runner 専用ユーザーと対象ディレクトリの権限を確認してから有効にする
