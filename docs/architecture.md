# アーキテクチャ

agent-hub が「何を・どこで・どう」担っているかの見取り図。コードを読む前の地図として、また用語をそろえるために使う。

関連: [README](../README.md)（全体像・使い方）／[setup](setup.md)（導入）／[development](development.md)（コードの歩き方）／[recipes](recipes.md)（レシピの遷移）／[api](api.md)

- [1. 責務分担](#1-責務分担)
- [2. データモデル](#2-データモデル)
- [3. Task のライフサイクル](#3-task-のライフサイクル)
- [4. 用語集](#4-用語集)

---

## 1. 責務分担

3 つのプロセスと 1 つの頭脳で成り立っている。境界は「決定論でよいものは hub、賢さが要るものは AI」で引いている。

```
┌─ あなたの Claude Code セッション（オーケストレーター＝頭脳）────────────┐
│  「誰に何を頼み、どう突き合わせるか」を考える。MCP 経由で hub を叩く。   │
└───────────────┬──────────────────────────────────────────────────────┘
                │ MCP (bin/hub-mcp) : team / review_panel / parallel / dispatch …
                ▼
┌─ Hub（1 台に常駐）── agent_hub/server.py ─────────────────────────────┐
│  HTTP API + 認証 + SSE + 台帳(SQLite) + Web UI + レシピ + スケジューラ  │
│  ・レシピ   = 決定論のオーケストレーション（recipes.py）                 │
│  ・台帳     = すべての run/task/message/artifact を永続化（store.py）    │
│  ・UI       = 台帳を横並び／時系列で見る（ui.py, SSE でライブ）          │
│  ・リーパー = 迷子 task の回収 / スケジューラ = 定期ミッション + 古い転写の削除 │
└───────▲───────────────────────────────────────────▲──────────────────┘
        │ long-poll: POST /api/tasks/claim          │ 逐次 POST: /api/messages
        │ (Runner は wait=30 で待つ)                 │           /api/tasks/{id}/finish
        ▼                                           │
┌─ Runner（各マシンに常駐）── agent_hub/runner.py ──┴──────────────────┐
│  自分宛の task を掴む → アダプタで実 CLI/API を起動 → 出力を hub へ流す  │
│  アダプタ(adapters.py): claude / codex / api / command / kimi / cursor / grok / fake │
└──────────────────────────────────────────────────────────────────────┘
```

| コンポーネント | ファイル | 責務 | 持たないもの |
|---|---|---|---|
| **オーケストレーター** | （あなたの Claude Code） | 何を誰に頼むか・突き合わせの判断 | 実行環境・記憶 |
| **Hub / server** | `server.py` | HTTP・認証・SSE 配信・task の claim 仲介・リーパー・スケジューラ・通知の発火 | エージェントの実行そのもの |
| **レシピ** | `recipes.py` | run のフェーズを決定論で進める状態機械（task 生成・集計） | AI の賢さ（判断は AI 側） |
| **台帳 / store** | `store.py` | SQLite への読み書き、SSE イベントの発火元 | HTTP・ビジネスロジック |
| **Web UI** | `ui.py` | 台帳の可視化（フリート／ミッション／結論） | データの真実（読むだけ。UI 専用 API は無い） |
| **Runner** | `runner.py` | task の claim・アダプタ起動・出力転送・キャンセル検知・heartbeat | 誰に何を頼むかの判断 |
| **アダプタ** | `adapters.py` | 各ベンダーの CLI / API を共通の stream に正規化 | run 全体の進行 |
| **リーグ** | `league.py` | 匿名採点の集計・leaderboard・おすすめ配役 | task 実行 |
| **通知** | `notify.py` | ntfy へのプッシュ（依存ゼロ・別スレッド・失敗は握りつぶす） | 判断ロジック |

**要点**: hub は「手足（Runner）」と「記憶（台帳＋UI）」だけを持つ。制御の賢さは Claude Code に任せ、再現したい型（分散→評価→統合など）だけを決定論の**レシピ**として hub に固定してある。

依存は Python 3.9+ 標準ライブラリ + SQLite のみ。外部パッケージゼロなので Jetson / ARM でもそのまま動く。

---

## 2. データモデル

台帳は SQLite 1 ファイル（既定 `~/.agent-hub/hub.sqlite3`、WAL モード）。全テーブルは `store.py` の `SCHEMA` に定義。
JSON カラム（`spec` / `state` / `meta` / `data`）はアプリ側で `dumps` / `loads` する。ID は `new_id()` が `<prefix>_<hex12>` を生成（`run_…` / `task_…` / `art_…` / `sch_…`）。時刻は ISO 8601・UTC・ミリ秒（`now_iso()`）。

### テーブル関係

```
projects ─┬─< runs ──< tasks ──< messages
          │             │    └──< artifacts
          └─< schedules ┘ (schedule が run を産む: run.spec.schedule_id)
agents  … name で tasks.agent / claimed_by と論理的に対応（外部キーではない）
```

### 主要テーブル

**runs** — 1 つのミッション（レシピ 1 実行）。

| カラム | 意味 |
|---|---|
| `id` | `run_…` |
| `project` / `title` / `recipe` | 所属プロジェクト・表題・レシピ名（`single` / `parallel` / `review_panel` / `team`） |
| `status` | `running` / `done` / `failed` / `cancelled` |
| `spec` (JSON) | 起動時の入力（solvers、members、synthesizer、models、angles、`notify`、`parent_run` など）。**不変** |
| `state` (JSON) | 進行状態。`phase`（現フェーズ名）を必ず持つ。レシピが書き換える（`aliases` / `assignments` / `results` …） |
| `summary` | 完了時の最終まとめ（最終回答・統合成果物など） |
| `created_by` / `created_at` / `updated_at` | `hubctl` / `claude-code-mcp` / `schedule` / UI など |

**tasks** — エージェント 1 人への 1 依頼。run に属す（`POST /api/tasks` の単発は `run_id=NULL`）。

| カラム | 意味 |
|---|---|
| `id` | `task_…` |
| `run_id` | 親 run（単発は NULL） |
| `step` | レシピ内の役割。`run` / `plan` / `solve` / `review` / `synthesize` / `work` / `integrate` / `finalize` / `task` |
| `agent` | **宛先**エージェント名（誰が掴むべきか） |
| `prompt` / `workdir` | 依頼文・実行ディレクトリ（Runner マシン上のパス） |
| `status` | `queued` → `running` → `done` / `failed` / `cancelled`（[§3](#3-task-のライフサイクル)） |
| `claimed_by` | 実際に掴んだ Runner の識別子（`name@host`）。古い Runner からの finish を拒否するのに使う |
| `result` / `error` | 成果・エラー |
| `meta` (JSON) | `model` / `angle` / `retries` / `review`（採点）/ `duration_s` / `exit_code` / `session_id` / `usage` / `host` / `kind`。finish 時にマージ |
| `created_at` / `started_at` / `finished_at` / `updated_at` | |

**agents** — heartbeat で自己申告する在席簿。
`name`(PK) / `kind` / `host` / `status`(`idle` / `busy`) / `current_task` / `meta`(`{model, description, command}`) / `last_seen`(epoch)。
`list_agents()` は `now - last_seen < 90s` を `online` として付与（DB には保存しない導出値）。

**messages** — AI の発話・思考・ツール呼び出しの逐次ログ（会話の記憶＝transcript）。
`id`(自動採番、単調増加) / `task_id` / `run_id` / `ts` / `actor` / `role` / `content` / `data`(JSON)。
`role` は `assistant` / `thinking` / `tool_use` / `tool_result` / `system` / `stderr` / `result`。`after_id` で差分取得でき、SSE 断からの再同期に使う。
**完了した run の messages は 14 日で自動削除される**（スケジューラが日次で `prune_old`。runs / tasks / `result` / `summary` は残る）。

**artifacts** — 成果物ファイル。メタは DB、実体は `artifact_dir`（既定 `~/.agent-hub/artifacts/<id>_<name>`）。
`id` / `task_id` / `run_id` / `kind` / `name` / `path` / `summary` / `created_at`。

**schedules** — 定期ミッション。
`id`(`sch_…`) / `project` / `title` / `recipe` / `spec` / `interval_sec` / `next_at` / `last_run_id` / `enabled` / `notify`(`always` / `on_failure` / `on_report`) / `created_at`。
スケジューラ（30 秒 tick）が `claim_due_schedules()` で `next_at <= now` を掴み、同じロック内で `next_at` を今より先へ **coalesce** して進める（遅延した tick でも二重発火しない）。前回の run がまだ `running` ならその回はスキップ。

### 並行性

`Store` は 1 本の `sqlite3` 接続を 1 個の `RLock` で直列化する。claim / finish / レシピの advance のような複数文の操作は同じロックを保持したまま行うため、SELECT → UPDATE の間に割り込まれない（[§3](#3-task-のライフサイクル) の atomic claim がこれで成立）。
書き込みのたびに `emit()` が SSE リスナへイベント（`run` / `task` / `message` / `artifact` / `agent` / `schedule`）を配る。

### 通知

run が `done` / `failed` に**遷移した瞬間**に 1 回だけ、`run.spec.notify` の方針で ntfy へ送る（`HUB_NTFY_URL` 未設定なら何もしない）。
`always`（既定）／`on_failure`／`on_report`（summary 末尾に `{"notify": true}` の JSON があるときだけ。定期ミッションの既定）。

---

## 3. Task のライフサイクル

task は「宛先エージェントを決めて queue に積む → Runner が掴む → 実行 → 決着」を辿る。状態は 5 つ、遷移は台帳の関数がすべて atomic に行う。

```
                    claim_next()               finish_task(done)
   create_task ──▶ queued ─────────▶ running ───────────────────▶ done
                     ▲                 │  │      finish_task(failed)
                     │ requeue         │  └───────────────────────▶ failed
       requeue_task()│ (retries<1)     │
                     └─────────────────┘  cancel_queued()
                       (迷子 1 回まで)    ┌───────────────────────▶ cancelled
   queued/running ──────────────────────┘  (run 中止・Runner が subprocess を kill)
```

| 遷移 | 実行者 | 関数 | 不変条件 |
|---|---|---|---|
| 生成 → `queued` | レシピ / API | `create_task` | 宛先 `agent` と `step` が決まっている |
| `queued` → `running` | Runner | `claim_next` | 同じ agent 宛の**最古**を 1 件だけ。`status='queued'` を条件に UPDATE するので同時 claim でも 1 人だけが勝つ |
| `running` → `done` / `failed` | Runner | `finish_task` | 終端状態は**冪等**（二重・遅延 finish は無視）。`claimed_by` 不一致なら上書き拒否（回収済みの古い Runner を防ぐ） |
| `running` → `queued` / `failed` | Hub（リーパー） | `requeue_task` | Runner を見失った時。`retries<1` なら再 queue、2 度目は `failed: lost twice` |
| `queued` / `running` → `cancelled` | API | `cancel_queued` | run 中止時に一括。Runner はポーリングで気づき subprocess を kill |

リーパーは 60 秒ごとに `running` を点検し、開始から 120 秒以上経った task のうち (a) エージェントが `idle` で別のことをしている、または (b) 600 秒以上 heartbeat が無いものを迷子とみなす。

### run が進む仕組み（イベント駆動）

1. run 作成 → レシピの `start()` が初期 task（例 `solve` 群）を作り `state.phase` を立てる。
2. Runner が `POST /api/tasks/claim` を long-poll（Runner は 30 秒待ち、Hub 側上限 55 秒。新 task 投入で即起床）→ 掴んだらアダプタを起動し、出力を `POST /api/messages` に逐次送り、終わったら `POST /api/tasks/{id}/finish`。
3. finish を受けた server が `Orchestrator.on_task_finished(task)` を呼ぶ → 台帳ロック内で「その run に `queued` / `running` が残っていないか」を判定し、`_advance_<recipe>()` が次フェーズの task を生成、または run を締める。
4. `store` の書き込みが SSE イベントを発火 → UI がライブ更新。

レシピ別のフェーズ遷移（`solve → review → synthesize` など）の詳細は [recipes](recipes.md)。

### Runner 側の要点

- 発見: `runner.json` の `agents[]` を読み、各エージェントを 1 ワーカースレッドとして起動（**1 エージェント＝同時 1 task**）。
- claim: `{agents:[自分], wait:30}` で long-poll。空振りしても 30 秒ごとに heartbeat を打って在席を更新。実行中も 30 秒ごとに `busy` heartbeat。
- 実行: アダプタが stream を返す間、メッセージを 20 件 or `flush_interval` 秒ごとにまとめて flush。
- キャンセル検知: 別スレッドが 10 秒ごとに `GET /api/tasks/{id}` を見て、`running` でなくなったら subprocess を kill。
- finish 転送: 失敗しても最大 60 回（約 10 分）リトライ（Hub 再起動中でも決着を落とさない）。

---

## 4. 用語集

| 用語 | 意味 |
|---|---|
| **Hub** | 1 台に常駐する中枢プロセス（`server.py`）。API・SSE・台帳・UI・レシピ・リーパー・スケジューラを内包。 |
| **Runner** | 各マシンに常駐し、自分宛 task を掴んで実 CLI を回すワーカー（`runner.py`）。 |
| **Agent（エージェント）** | Runner が管理する 1 つの実行主体（例 `claude-aspa1`）。名前＝アカウント／マシン／CLI の組で **Hub 全体で一意**。同時 1 task。 |
| **Adapter（アダプタ）／kind** | 各ベンダーの CLI / API を共通の stream に正規化する層。`claude` / `codex` / `api` / `command` / `kimi` / `cursor` / `grok` / `webhook` / `fake`。詳細は [agents](agents.md)。 |
| **Orchestrator（オーケストレーター）** | 「誰に何を頼むか」を判断する頭脳＝あなたの Claude Code セッション。MCP 経由で hub を操作。（コード上の `Orchestrator` クラスはレシピの状態機械で、別物） |
| **Recipe（レシピ）** | 再現したい協働の型を決定論で固定した状態機械。`single` / `parallel` / `review_panel` / `team`。詳細は [recipes](recipes.md)。 |
| **Run（ラン）／ミッション** | レシピ 1 回の実行。UI では「ミッション」。複数の task を束ねる。 |
| **Task（タスク）** | エージェント 1 人への 1 依頼。`step` がレシピ内の役割を表す。 |
| **Step（ステップ）** | task のレシピ内役割（`solve` / `review` / `synthesize` / `plan` / `work` / `integrate` / `finalize` / `run` / `task`）。 |
| **Phase（フェーズ）** | run の現在地。`run.state.phase` に入る。同じフェーズの task が出揃うと次へ。最終は `finished`。 |
| **Message（メッセージ）／transcript** | AI の発話・思考・ツール呼び出しの 1 行ログ。会話の記憶であり UI の時系列の素。 |
| **Artifact（アーティファクト）** | 成果物ファイル。メタは DB、実体は `artifact_dir`。 |
| **Spec** | run 起動時の入力（不変）。solvers・members・synthesizer・models・angles など。 |
| **State** | run の進行状態（レシピが書き換える）。`phase`・`aliases`・`assignments`・`results` 等。 |
| **claim / long-poll** | Runner が `/api/tasks/claim` で task を取りに行く動き。新規投入で即起床。 |
| **heartbeat** | Agent の在席自己申告。90 秒以内に届いていれば `online`。 |
| **リーパー（reaper）** | 迷子 task を回収する Hub のスレッド。1 回目は `queued` に戻し、2 回目で `failed`。 |
| **Schedule（定期ミッション）** | 一定間隔で run を自動起動する登録。coalesce で二重発火を防ぐ。 |
| **League / leaderboard（リーグ表）** | `review_panel` / `parallel` の匿名相互採点を集計した成績表と、それに基づくおすすめ配役（`league.py`）。 |
| **Alias（別名）** | レビューを匿名化するための記号（A / B / C …）。`run.state.aliases` に対応表。 |
| **Follow-up（続きを頼む）** | 完了した run に追加依頼する UI 機能。新しい run の `spec.parent_run` に元 run を、`claude` なら `resume_session` で会話を再開。 |
| **SSE** | `/api/stream` の Server-Sent Events。`run` / `task` / `message` / `artifact` / `agent` / `schedule` を配信し UI をライブ更新。 |
| **HUB_TOKEN / HUB_READ_TOKEN** | 書き込み用トークン／閲覧専用トークン。認証の詳細は [api](api.md#認証)。 |
