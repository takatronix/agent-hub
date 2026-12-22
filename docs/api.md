# HTTP API リファレンス

`agent_hub/server.py` が公開する全ルートと認証、SSE イベントのリファレンス。レスポンス例は隔離した空のデータベースに対して実際に取得したもの。

関連: [architecture](architecture.md)（データモデル・用語）／[recipes](recipes.md)（`POST /api/runs` の `spec`）／[mcp-and-cli](mcp-and-cli.md)（同じ API を叩く MCP / hubctl）／[setup](setup.md#2-env-リファレンス全キー)（トークンの設定）

例では Hub を `http://127.0.0.1:8765` で起動し、書き込みトークンを設定済みとする。

```bash
export HUB_URL=http://127.0.0.1:8765
export HUB_TOKEN=change-me-write-token
export HUB_READ_TOKEN=change-me-read-token
```

`run_*` / `task_*` / `art_*` / `sch_*`、時刻、`last_seen` は実行ごとに変わる。artifact のホスト固有な一時ディレクトリだけ `/tmp/hub-data` に置き換えている。

## 認証

`HUB_TOKEN` が未設定なら全ルートが認証なしで開く（起動ログ `auth: OPEN`）。設定した場合は、次のいずれかでトークンを渡す。

```bash
# 推奨。シェル履歴やアクセスログに残りにくい
curl -H "Authorization: Bearer $HUB_TOKEN" "$HUB_URL/api/agents"

# Runner などでも利用可能
curl -H "X-Hub-Token: $HUB_TOKEN" "$HUB_URL/api/agents"

# EventSource やブラウザ UI 用。URL に残るので用途を限定する
curl "$HUB_URL/api/stream?token=$HUB_READ_TOKEN"
```

| 提示する値 | GET / HTML / SSE | POST |
|---|---:|---:|
| `HUB_TOKEN` | 可 | 可 |
| `HUB_READ_TOKEN` | 可 | 不可 (`401`) |
| なし・不一致 | `/api/health` だけ可 | `/api/health` だけ可 |

`/api/health` は認証不要。Web UI の `/`、`/runs/...`、`/projects/...` も、認証有効時は read token 以上が必要。認証失敗は次の JSON を返す。

```http
HTTP/1.1 401 Unauthorized
Content-Type: application/json; charset=utf-8

{"error":"unauthorized"}
```

## 共通仕様

- JSON を送る POST では `Content-Type: application/json` を付ける。
- JSON レスポンスは `Content-Type: application/json; charset=utf-8`、`Cache-Control: no-store`。
- 作成系は `201 Created`、それ以外の正常系は原則 `200 OK`。例外として project と heartbeat は作成時も `200`。
- JSON 本文が配列など object 以外なら `400 {"error":"body must be an object"}`、壊れた JSON なら `400`。
- API の未知ルートは `404 {"error":"no route GET /api/nope"}`、個別リソースがなければ原則 `404`。
- 日時は UTC の ISO 8601 (`2026-08-27T05:28:05.929Z`)、`last_seen` と health の `time` は Unix time。
- 一覧の `limit` は数値文字列を指定する。不正な整数など、明示的に検証されていない入力は `500` になり得る。

以下の省略形を使うと POST 例を短く書ける。

```bash
curl_json() {
  curl -sS -H "Authorization: Bearer $HUB_TOKEN" \
    -H 'Content-Type: application/json' "$@"
}
```

## 全ルート一覧

### Web UI

| Method | Path | 応答 |
|---|---|---|
| GET | `/` | SPA の HTML |
| GET | `/runs/{run_id}` | 同じ SPA の HTML。クライアント側で run 詳細を表示 |
| GET | `/projects/{project}` | 同じ SPA の HTML。クライアント側で project を表示 |

上記以外の非 API パスは `404 {"error":"not found"}`。

### Health・project・agent・リーグ

| Method | Path | 入力 | 正常応答 |
|---|---|---|---|
| GET, POST | `/api/health` | なし | `200 {ok,time}`。POST も現実装では同じ応答だが、監視には GET を推奨 |
| GET | `/api/projects` | なし | `200 {projects:[...]}`。各要素に `run_count` を追加 |
| POST | `/api/projects` | `name` 必須。`title=name`、`description=""` | `200 {project}`。同名なら既存値を返し、更新しない |
| GET | `/api/agents` | なし | `200 {agents:[...]}`。各要素に直近 90 秒基準の `online` を追加 |
| POST | `/api/agents/heartbeat` | `name` 必須。`kind="unknown"`, `host=""`, `status="idle"`, `current_task=null`, `meta={}` | `200 {agent}`。同名を upsert |
| POST | `/api/agents/{name}/delete` | 本文不要。`name` は URL encode | `200 {deleted:boolean}`。台帳から消えるだけで、Runner が生きていれば次の heartbeat で復活する |
| GET | `/api/leaderboard` | なし | `200 {leaderboard,categories,categories_ja}` |
| GET | `/api/recommend` | query: `prompt=""`, `category=自動判定`, `k=3` | `200 {recommend}` |
| POST | `/api/recommend` | 同名の JSON fields。query より本文を優先 | `200 {recommend}` |

### Run

| Method | Path | 入力 | 正常応答 |
|---|---|---|---|
| GET | `/api/runs` | query: `project`, `limit=50`, `parent` | `200 {runs:[...]}`。新しい順 |
| POST | `/api/runs` | `recipe`, `title`, `spec` 必須。`project="default"`, `created_by=""` | `201 {run}` |
| GET | `/api/runs/{run_id}` | なし | `200 {run}`。`tasks` と `artifacts` を含む |
| GET | `/api/runs/{run_id}/messages` | query: `after=0`, `limit=5000` | `200 {messages:[...]}`。ID 昇順、`id > after` |
| POST | `/api/runs/{run_id}/cancel` | 本文不要 | `200 {run}`。run と queued/running task を `cancelled` にする |

`recipe` は `single` / `parallel` / `review_panel` / `team` のいずれか。recipe ごとの `spec`（と全レシピ共通の `workdir` / `models` / `notify` / `parent_run`）は [recipes.md](recipes.md) を参照。spec 不備（solver 1 人など）は `400`。`parent` は `run.spec.parent_run` が一致する run だけを、取得済みの `limit` 件から絞り込む。

### Task・message・artifact

| Method | Path | 入力 | 正常応答 |
|---|---|---|---|
| GET | `/api/tasks` | query: `run_id`, `status`, `agent`, `project`, `limit=100` | `200 {tasks:[...]}`。作成時刻昇順 |
| POST | `/api/tasks` | `prompt`, `agent` 必須。`project="default"`, `title=prompt先頭60文字`, `workdir=null`, `meta={}` | `201 {task}`。recipe を持たない単独 task（`run_id=null`。UI には出ない） |
| POST | `/api/tasks/claim` | `agents=[]`, `claimed_by="runner"`, `wait=0` | `200 {task}`。該当なしは `task:null` |
| GET | `/api/tasks/{task_id}` | なし | `200 {task}`。`messages` を追加 |
| POST | `/api/tasks/{task_id}/finish` | `status="done"`, `result`, `error`, `meta`, `claimed_by` | `200 {task}` |
| POST | `/api/messages` | 単一 message、または `{items:[message,...]}` | `201 {count,last_id}` |
| POST | `/api/artifacts` | 下記参照 | `201 {artifact}` |
| GET | `/api/artifacts/{artifact_id}/content` | なし | `200 text/plain; charset=utf-8` で保存内容 |

`claim.wait` は秒で、サーバー側で最大 55 秒に制限される（Runner は 30 を送る）。`agents` のいずれか宛てで最古の queued task を原子的に claim する。`finish.status` は `done` / `failed` / `cancelled` のみ。terminal task への再 finish は既存値を返すため冪等。`claimed_by` が現在の claimant と違う場合も stale runner とみなし、上書きしない。

message の fields は `task_id`, `run_id`, `actor="?"`, `role="assistant"`, `content=""`, `data={}`, `ts=現在時刻`。`task_id` だけを渡すと、その task の `run_id` を補完する。

artifact の fields は `kind="file"`, `name="artifact"`, `content=""`, `summary=""`, `task_id`, `run_id`。`task_id` だけなら `run_id` を補完する。作成レスポンスの `path` は Hub ホスト上の保存先であり、クライアントからの取得には `/content` を使う。

### Schedule

| Method | Path | 入力 | 正常応答 |
|---|---|---|---|
| GET | `/api/schedules` | なし | `200 {schedules:[...]}` |
| POST | `/api/schedules` | `title`, `recipe`, `interval_sec` 必須。`project="default"`, `spec={}`, `notify="on_report"` | `201 {schedule}` |
| POST | `/api/schedules/{schedule_id}/toggle` | 本文不要 | `200 {schedule}`。`enabled` を 0/1 反転 |
| POST | `/api/schedules/{schedule_id}/run_now` | 本文不要 | `201 {run}`。enabled の値に関係なく即時起動 |
| POST | `/api/schedules/{schedule_id}/delete` | 本文不要 | `200 {deleted:boolean}` |

`recipe` は 4 種類、`interval_sec` は正の整数。`spec` は object、`notify` は `always` / `on_failure` / `on_report` のいずれか。`run_now` は schedule の `last_run_id` も更新する。スケジューラは 30 秒ごとに `next_at` を過ぎた schedule を起動し（遅延分は coalesce）、前回の run がまだ `running` ならスキップする。

### OAuth（`/mcp` 用。`HUB_MCP_OAUTH_URL` がある時だけ）

オーナー側（`hubctl oauth-*` が叩く）。OAuth がオフの Hub にはこの道が無い（今まで通り 404）。

| Method | Path | 入力 | 返り値 |
|---|---|---|---|
| `POST` | `/api/oauth/passcode` | なし（書き込みトークン） | `201 {passcode, expires_in}`。同意ページに打つ 1 回きりの合言葉。前の物は無効になる |
| `GET` | `/api/oauth/grants` | なし | `{grants:[{id,client,status,created_at,last_used_at,expires_at,revoked_at}], resource}`。トークンは含まない |
| `POST` | `/api/oauth/grants/{id}/revoke` | `id` は grant の id か `all` | `{revoked: 件数}` |

クライアント側の道（`/.well-known/oauth-…`、`/mcp/oauth/register|authorize|token`。鍵なし）は [mcp-and-cli](mcp-and-cli.md#claude-のカスタムコネクタoauth)。

### Event stream

| Method | Path | 入力 | 応答 |
|---|---|---|---|
| GET | `/api/stream` | query: `run_id`（任意）、`token`（EventSource 用） | `200 text/event-stream; charset=utf-8` |

詳細は「[SSE](#sse)」を参照。

## curl と実レスポンス例

### Agent を登録して run を作る

```bash
curl_json -X POST "$HUB_URL/api/agents/heartbeat" -d '{
  "name":"codex-mac","kind":"codex","host":"macstudio",
  "status":"idle","meta":{"model":"gpt-5"}
}' | jq
```

```json
{
  "agent": {
    "name": "codex-mac",
    "kind": "codex",
    "host": "macstudio",
    "status": "idle",
    "current_task": null,
    "meta": {"model": "gpt-5"},
    "last_seen": 1787808485.9290261
  }
}
```

```bash
curl_json -X POST "$HUB_URL/api/runs" -d '{
  "recipe":"single","project":"demo","title":"API example",
  "created_by":"curl",
  "spec":{"prompt":"Reply OK","agent":"codex-mac"}
}' | tee /tmp/run.json | jq

RUN_ID=$(jq -r '.run.id' /tmp/run.json)
```

```json
{
  "run": {
    "id": "run_c364b4e20bca",
    "project": "demo",
    "title": "API example",
    "recipe": "single",
    "status": "running",
    "spec": {"prompt": "Reply OK", "agent": "codex-mac"},
    "state": {"phase": "run"},
    "summary": "",
    "created_by": "curl",
    "created_at": "2026-08-27T05:28:05.929Z",
    "updated_at": "2026-08-27T05:28:05.929Z"
  }
}
```

作成直後のレスポンスには task がない。詳細取得では `tasks` と `artifacts` が加わる。

```bash
curl -sS -H "Authorization: Bearer $HUB_READ_TOKEN" \
  "$HUB_URL/api/runs/$RUN_ID" | jq
```

```json
{
  "run": {
    "id": "run_c364b4e20bca",
    "project": "demo",
    "title": "API example",
    "recipe": "single",
    "status": "running",
    "spec": {"prompt": "Reply OK", "agent": "codex-mac"},
    "state": {"phase": "run"},
    "summary": "",
    "created_by": "curl",
    "created_at": "2026-08-27T05:28:05.929Z",
    "updated_at": "2026-08-27T05:28:05.929Z",
    "tasks": [{
      "id": "task_0412771b3dd3",
      "run_id": "run_c364b4e20bca",
      "project": "demo",
      "step": "run",
      "title": "API example",
      "prompt": "Reply OK",
      "agent": "codex-mac",
      "workdir": null,
      "status": "queued",
      "claimed_by": null,
      "result": null,
      "error": null,
      "meta": {"label": null},
      "created_at": "2026-08-27T05:28:05.929Z",
      "started_at": null,
      "finished_at": null,
      "updated_at": "2026-08-27T05:28:05.929Z"
    }],
    "artifacts": []
  }
}
```

### Runner 相当の claim、message、finish

```bash
curl_json -X POST "$HUB_URL/api/tasks/claim" -d '{
  "agents":["codex-mac"],
  "claimed_by":"runner@macstudio",
  "wait":30
}' | jq
```

応答の task は `status:"running"`、`claimed_by:"runner@macstudio"` となり、`started_at` が入る。

```bash
TASK_ID=task_0412771b3dd3

curl_json -X POST "$HUB_URL/api/messages" -d "{
  \"items\":[{
    \"task_id\":\"$TASK_ID\",\"actor\":\"codex-mac\",
    \"role\":\"assistant\",\"content\":\"working\"
  }]
}" | jq
```

```json
{"count": 1, "last_id": 1}
```

```bash
curl_json -X POST "$HUB_URL/api/tasks/$TASK_ID/finish" -d '{
  "status":"done","result":"OK","meta":{"duration_s":0.2},
  "claimed_by":"runner@macstudio"
}' | jq '.task | {id,status,result,meta,finished_at}'
```

```json
{
  "id": "task_0412771b3dd3",
  "status": "done",
  "result": "OK",
  "meta": {"label": null, "duration_s": 0.2},
  "finished_at": "2026-08-27T05:28:05.931Z"
}
```

single recipe ではこの finish を契機に run も `status:"done"`、`state.phase:"finished"`、`summary:"OK"` へ進む。

### Artifact

```bash
curl_json -X POST "$HUB_URL/api/artifacts" -d "{
  \"kind\":\"text\",\"name\":\"answer.txt\",\"content\":\"artifact body\",
  \"summary\":\"sample\",\"task_id\":\"$TASK_ID\"
}" | jq
```

```json
{
  "artifact": {
    "id": "art_4b6228219adf",
    "task_id": "task_0412771b3dd3",
    "run_id": "run_c364b4e20bca",
    "kind": "text",
    "name": "answer.txt",
    "path": "/tmp/hub-data/artifacts/art_4b6228219adf_answer.txt",
    "summary": "sample",
    "created_at": "2026-08-27T05:28:05.932Z"
  }
}
```

```bash
curl -sS -H "Authorization: Bearer $HUB_READ_TOKEN" \
  "$HUB_URL/api/artifacts/art_4b6228219adf/content"
```

```text
artifact body
```

### Schedule

```bash
curl_json -X POST "$HUB_URL/api/schedules" -d '{
  "project":"demo","title":"hourly","recipe":"single",
  "interval_sec":3600,"notify":"on_report",
  "spec":{"prompt":"scheduled","agent":"codex-mac"}
}' | jq
```

```json
{
  "schedule": {
    "id": "sch_752521ba4213",
    "project": "demo",
    "title": "hourly",
    "recipe": "single",
    "spec": {"prompt": "scheduled", "agent": "codex-mac"},
    "interval_sec": 3600,
    "next_at": "2026-08-27T06:28:05.932Z",
    "last_run_id": null,
    "enabled": 1,
    "notify": "on_report",
    "created_at": "2026-08-27T05:28:05.932Z"
  }
}
```

### Leaderboard と recommend

```bash
curl -sS -H "Authorization: Bearer $HUB_READ_TOKEN" \
  "$HUB_URL/api/leaderboard" | jq
```

採点済み run がない場合の実レスポンス。

```json
{
  "leaderboard": {},
  "categories": ["algorithm", "robotics", "debugging", "design", "docs", "math", "data", "web", "infra", "other"],
  "categories_ja": {
    "algorithm": "アルゴリズム",
    "robotics": "ロボット/ROS",
    "debugging": "デバッグ",
    "design": "設計",
    "docs": "文書/仕様",
    "math": "数理",
    "data": "データ",
    "web": "Web",
    "infra": "インフラ",
    "other": "その他"
  }
}
```

```bash
curl_json -X POST "$HUB_URL/api/recommend" \
  -d '{"prompt":"READMEを整理する","category":"docs","k":1}' | jq
```

```json
{
  "recommend": {
    "category": "docs",
    "solvers": ["codex-mac"],
    "synthesizer": "codex-mac",
    "reason": {"codex-mac": 5.0}
  }
}
```

recommend は online かつ `kind != "fake"` の agent だけを候補にする。`category` を省略すると prompt のキーワードから推定する。計算式は [recipes.md](recipes.md#配役の推薦--recommendboard-category-online-k3)。

## SSE

全イベントを購読するには次を実行する。`curl -N` は受信をバッファせず表示する。

```bash
curl -N -H "Authorization: Bearer $HUB_READ_TOKEN" \
  "$HUB_URL/api/stream"
```

1 つの run に絞る場合:

```bash
curl -N "$HUB_URL/api/stream?run_id=$RUN_ID&token=$HUB_READ_TOKEN"
```

接続直後に comment が届き、イベントが 15 秒なければ ping comment が届く。

```text
: connected

: ping

```

message を追加した際の実イベント例。SSE の `event:` と JSON 内の `event` は同じ値。

```text
event: message
data: {"event": "message", "message": {"id": 3, "task_id": null, "run_id": "run_4f97358ec7ff", "ts": "2026-08-27T05:26:53.456Z", "actor": "probe", "role": "assistant", "content": "SSE hello", "data": {}}}

```

| `event:` | `data` の主 payload | 発生例 | `run_id` filter の対象 |
|---|---|---|---:|
| `run` | `run` | run 作成・状態更新 | 可 (`run.id`) |
| `task` | `task` | task 作成・claim・finish・cancel・requeue | 可 (`task.run_id`) |
| `message` | `message` | message 追加 | 可 (`message.run_id`) |
| `artifact` | `artifact` | artifact 追加 | 可 (`artifact.run_id`) |
| `agent` | `agent` | heartbeat・削除 | 不可。filter なしの購読だけに届く |
| `schedule` | `schedule` | 作成・toggle・run_now の更新・削除 | 不可。filter なしの購読だけに届く |

`run_id` を指定した購読では、その run と紐づく run / task / message / artifact だけが届く。各接続の待ち行列は最大 1000 件で、満杯時は新しいイベントが破棄される。SSE に履歴再送や event ID はないため、再接続後は run 詳細と `messages?after=<last_id>` を取り直す。

## エラー例

```bash
curl_json -X POST "$HUB_URL/api/projects" -d '{}'
# => HTTP 400  {"error":"missing name"}

curl -H "Authorization: Bearer wrong" "$HUB_URL/api/runs"
# => HTTP 401  {"error":"unauthorized"}

curl -H "Authorization: Bearer $HUB_READ_TOKEN" "$HUB_URL/api/runs/not-found"
# => HTTP 404  {"error":"run not found"}

curl -H "Authorization: Bearer $HUB_READ_TOKEN" "$HUB_URL/api/nope"
# => HTTP 404  {"error":"no route GET /api/nope"}
```
