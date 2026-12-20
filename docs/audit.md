# 流れの台帳（flow ledger）

ハブを通る物を「誰から・誰へ・何を・どれだけ・どうなったか」で 1 行ずつ残し、Web UI の `/flow` で見る仕組み。
目的は 2 つ: **AI 同士のやり取りを後から確かめられること**と、**データの量が見えること**。

- 置き場所: ハブのデータの場所（既定 `~/.agent-hub`）の `audit.sqlite3`。ハブ本体の `hub.sqlite3` とは別のファイル
- 本文（依頼文・結果）は入れない。入れるのは**大きさ（バイト）と SHA-256**だけ。鍵・トークンも入れない
- 追記だけ。1 行ごとに前の行のハッシュを入れた鎖（hash chain）になっていて、書き換え・抜け・並べ替えは検証で分かる
- 止める・断る動きは一切足していない。「気になる動き」は**印を付けて見せるだけ**

コード: `agent_hub/audit.py`（台帳の本体）、`flow.py`（集計・印・作り直し・コマンド）、`flow_http.py`（HTTP の口）、`ui_flow.py`（画面）。

## 何が残るか

| 種類（kind） | いつ | 誰から（src）→ 誰へ（dst） | 量 |
|---|---|---|---|
| `run.start` / `run.finish` | ミッション（single / parallel / team / review_panel）の始まりと終わり | 呼んだ側 → hub | 行き = 課題文、帰り = 最終結果 |
| `task.create` | エージェントへの仕事が 1 つできた | 呼んだ側 → エージェント | 行き = その依頼文 |
| `task.claim` | ランナーが仕事を受け取った | 呼んだ側 → エージェント（マシン名つき） | 行き = 渡した依頼文 |
| `task.finish` | 結果が返った（成功・失敗・**断った**・中止） | 呼んだ側 → エージェント | 帰り = 結果、トークン、費用、掛かった時間、トランスクリプトの行数と大きさ |
| `task.requeue` | 迷子の仕事をハブが回収した | hub → エージェント | – |
| `mcp.call` | `POST /mcp` の JSON-RPC 1 件（`tools/call`・`tools/list`・`initialize`…） | MCP の客 → hub | 行き = 引数、帰り = 返事 |
| `message.post` | 動いていない仕事・仕事なしの run へ、外から書き込まれた行 | 書いた側 → エージェント / hub | 行き = その行 |
| `artifact.add` | 成果物が置かれた | 置いた側 → hub | 行き = 中身 |
| `read.summary` | 読み出し（GET）のまとめ。客ごとに 1 時間に 1 行 | 読んだ側 → hub | 帰り = 返した量、件数、道ごとの内訳 |
| `auth.denied` | 鍵なし・鍵違い・読むだけの鍵で書こうとした、など（401） | unknown → hub | 件数（下記） |
| `api.rejected` | 書き込みを 4xx で断った（知らないレシピ、無い task、など） | 呼んだ側 → hub | 件数 |
| `api.write` | 成功で返したが、それ自身の行が無い書き込み（プロジェクト作成、推薦の問い合わせ、もう終わった task への結果 = `outcome: ignored`）。heartbeat・claim の空振り・走っている task の行は除く | 呼んだ側 → hub | 行きの大きさだけ（ハッシュ無し） |
| `agent.seen` / `agent.delete` | 新しいエージェントが現れた・マシンや種類が変わった・消された | 知らせた側 → エージェント | – |
| `schedule.change` | 定期ミッションを作った・止めた・消した | 変えた側 → hub | – |
| `settings.change` | この台帳の設定を変えた・変えようとして断られた | 変えた側 → hub | 何を何から何へ |
| `audit.prune` / `audit.alarm` | 古い行を整理した / 台帳の末尾が外から変えられていた | hub | – |

- webhook のエージェントは、ランナーが外へ POST する所はハブを通らないので、`task.claim`（渡した）と、返事の `mcp.call`（`submit_result`）＋ `task.finish` で残る
- レシピの後ろの段（レビュー・統合など）の `task.create` には、前の段の誰の答えが入りうるかを `detail.upstream` に入れる（量は依頼の側に入る）。図の点線がこれ
- トランスクリプトの 1 行ずつは台帳に入れない（`task.finish` に行数と大きさ）。読み出しも 1 件ずつは入れない（`read.summary`）。入れると、ランナーとブラウザーの定期の問い合わせで台帳が埋まる
- 鍵違い・断りは、同じ（相手のアドレス・鍵の種類・道）につき 1 分に 1 行。その間の分は次の行の `detail.count` に数える（外から連打されても台帳が埋まらないように）

### 1 行の列

`seq`（1 から続く番号）、`ts`（UTC）、`kind`、`src`、`src_kind`、`dst`、`dst_host`、`via`（`http-api` / `mcp-http` / `internal`）、
`cred`（どの鍵の種類で通ったか: `write-token` / `read-token` / `mcp-token` / `oauth` / `open` / `no-key` / `bad-key`。**鍵そのものは入れない**）、
`remote`（相手のアドレス）、`verified`、`run_id`、`task_id`、`recipe`、`step`、`outcome`、
`req_bytes` / `req_tokens` / `req_sha256`（行き）、`res_bytes` / `res_tokens` / `res_sha256`（帰り）、`cost_usd`、`duration_ms`、`detail`（小さい JSON）、
`prev_hash`、`hash`。

`req_tokens` はモデルの入力トークン（エージェントが自分で読んだファイルなども含む。依頼文だけのトークン数ではない）。

## 「誰から」はどこまで本当か

ハブの鍵は今、**客ごとに分かれていない**（`HUB_TOKEN` 1 つをランナー・hubctl・hub-mcp・Web UI が共用、`HUB_MCP_TOKEN` 1 つを遠くの MCP の客が共用）。
だからハブは「この鍵を持つ誰か」までしか確かめられない。台帳はそれを隠さない:

- `verified = 1` は、ハブ自身が出どころの時だけ（スケジューラ、ハブの回収）
- それ以外の `src` は**相手が名乗った名前**: `X-Hub-Client` ヘッダ、無ければ `created_by`。どちらも無ければ `unknown`（`src_kind = unknown`、画面に「不明」）
- `POST /mcp` から来た物は `mcp:<鍵の種類>`（例 `mcp:mcp-token`）。どの客かは分からない
- 鍵なし・鍵違いの相手が名乗った名前は使わない（`unknown`）

名乗りを自動で付ける仕組み:

- ランナーは、起動するエージェントの環境変数に `HUB_CLIENT=<エージェント名>` と `HUB_PARENT_TASK=<task id>` を入れる。エージェントの中から `hubctl` / `hub-mcp` でハブを呼ぶと、`HubClient` がそれをヘッダ（`X-Hub-Client`・`X-Hub-Parent-Task`）にして送る。これで「エージェントが別のエージェントを呼んだ」と、その**連鎖の深さ**が分かる
- ランナー自身は `runner@<マシン>`、Web UI は `web-ui` と名乗る

悪意のある AI はヘッダを外せる・偽れる。その時は `unknown` か別の名前になる（消えはしない。鍵の種類と相手のアドレスは残る）。
**本当に見分けるには鍵を客ごとに分ける**（各ランナー・各 MCP の客に別の鍵を出し、鍵から名前を決める）。これは入れていない。OAuth（`/mcp`）が入れば、つながりごとに見分けられる。

## 鎖と検証

各行の `hash` = SHA-256(`prev_hash` + 改行 + その行の全部の列を決まった順に並べた JSON)。最初の行の `prev_hash` は `0` が 64 個。

```bash
bin/hub-audit verify                      # ファイルを直に読む（ハブが止まっていてもよい）。切れていれば終了コード 1
bin/hub-audit head                        # 今の末尾 {seq, hash} を 1 行の JSON で出す
bin/hubctl audit verify                   # 動いているハブに頼む（画面の「今すぐ確かめる」と同じ）
bin/hubctl audit head --save heads.jsonl  # 末尾をファイルに足す（別のマシンで）
bin/hubctl audit verify --witness heads.jsonl
```

検証で分かる事: 行の中身が変わった（どの列でも）・行が抜けた・行が入れ替わった・行が足された。ハブは既定で 60 分ごとに自分でも確かめ、結果を画面に出す。

ハブの中での守り:

- 行を変える・消す API も MCP の道具も**無い**。SQL でも `UPDATE` / `DELETE` はトリガーで断る
- 動いているハブは、最後に自分が書いた末尾を覚えていて、次に書く時にファイルの末尾と違えば `audit.alarm` の行を残す（動いている間に末尾を消された・足された）
- 設定を変えられるのは Web UI からだけ。`/mcp` からは届かず、エージェント・ランナーと名乗る相手も断る。`HUB_ADMIN_TOKEN` を設定すると、その鍵（画面で打つ）が無ければ変えられない。変えた事・断った事は台帳に残る

### 限界（正直に）

**同じマシンでファイルを書ける者は、鎖を最初から作り直せる。** 秘密の鍵を使っていないので、作り直した鎖は検証を通る。
Mac Studio ではハブとエージェント（Claude Code など）が同じユーザーで動いているので、エージェントは `audit.sqlite3` を書ける。
末尾を切り落とす事も、鎖だけでは分からない。トリガーも、ファイルを書ける者なら外せる。

もう一段の守り（上から順に効く。**マシンの設定が要るので入れていない**）:

1. **末尾を別のマシンへ写す（witness）**。別のマシン（farm3 など）から定期的に `hubctl audit head --save heads.jsonl` を走らせ、
   ときどき `hubctl audit verify --witness heads.jsonl` で突き合わせる。作り直し・切り落としは、写した末尾と合わなくなるので分かる。口（`GET /api/audit/head`、`POST /api/audit/verify`）は入っている。足りないのはタイマーだけ
2. **ハブを別のユーザーで動かす**（エージェントのユーザーから `~/.agent-hub` を読めても書けないように）
3. OS の追記専用の印は、SQLite のファイルには使えない（SQLite は途中を書き換える）。使うなら、行を JSONL にも写してそのファイルに付ける（macOS `chflags sappnd`、Linux `chattr +a`。どちらも管理者の権限が要る）

## 気になる動きの印

台帳から数えて付ける（保存しない。しきい値を変えると過去の分も付け直る）。**何も止めない。**

| 印 | 何 | 既定 |
|---|---|---|
| 連鎖 `chain` | エージェントの仕事の中から出た呼び出しが、さらに別の呼び出しを生んだ | 深さ 2 以上 |
| 連打 `burst` | 同じ「誰から → 誰へ」に短い間に大量 | 600 秒に 20 件以上 |
| 大きい `size` | その相手のいつもの大きさ（30 日の中央値）より桁違い、または単に巨大 | 10 倍以上かつ 50 KB 以上、または 1 MB 以上 |
| 夜中 `night` | 人の UI・定期以外からの呼び出しが夜中にあった（ハブのマシンの時計） | 1 時〜6 時 |

## 画面

- `/flow`: 誰から誰への図（線の太さ = 量）、相手ごとの表、時間ごとの量（積み上げ。エージェント別・種類別）、気になる動き、1 件ずつの一覧（絞り込み・run へのリンク）、鎖の検証の結果。期間は 1 時間・24 時間・7 日・30 日
- `/settings`: 記録の on/off、残す期間、印のしきい値、検証の間隔、「今すぐ確かめる」。鍵とエージェントの囲い（sandbox・allow_remotes）は**見るだけ**

外の物（CDN・ライブラリ）は足していない。台帳から来る文字（エージェントの名前など）は全部エスケープして出す。

偽のデータで見る:

```bash
PYTHONPATH=. python3 examples/flow_demo.py 8799     # http://127.0.0.1:8799/flow
```

## JSON の API

どれも `/api/` の他の口と同じ鍵（GET は `HUB_READ_TOKEN` でも可）。

### `GET /api/audit/summary?period=1h|24h|7d|30d`

```json
{
  "period": "24h", "from": "…Z", "to": "…Z", "recording": true,
  "totals": {"events": 202, "runs": 49, "calls": 73, "req_bytes": 1841936, "res_bytes": 5917275,
             "req_tokens": 1617834, "res_tokens": 279080, "cost_usd": 2.127,
             "failed": 3, "refused": 32, "cancelled": 1, "reads": 3401, "flagged": 58,
             "backfilled": 0, "unknown_caller": 0},
  "flags": {"chain": 1, "burst": 49, "size": 3, "night": 5},
  "nodes": [{"id": "claude-a", "kind": "agent", "host": "box-1", "out_bytes": 0, "in_bytes": 0, "calls": 0}],
  "edges": [{"src": "web-ui", "dst": "claude-a", "src_kind": "human-ui", "calls": 3,
             "req_bytes": 0, "res_bytes": 0, "req_tokens": 0, "res_tokens": 0, "cost_usd": 0.0,
             "failed": 0, "refused": 0, "cancelled": 0, "reads": 0, "flagged": 0}],
  "relays": [{"src": "claude-a", "dst": "codex-a", "calls": 2}],
  "series": {"bucket_sec": 3600, "start": ["…Z"],
             "by_agent": {"keys": ["claude-a", "hub"], "data": {"claude-a": {"bytes": [0], "calls": [0]}}},
             "by_kind":  {"keys": ["request", "result", "mcp", "read", "other"], "data": {}}},
  "chain": {"head": {"seq": 1750, "hash": "…", "rows": 1750, "first_seq": 1, "ts": "…Z", "at": "…Z"},
            "last_verify": {"ok": true, "rows": 1750, "first_seq": 1, "last_seq": 1750, "head_hash": "…",
                            "broken_at": null, "reason": "", "checked_at": "…Z", "ms": 12,
                            "anchor_seq": null, "alarms": 0, "write_errors": 0},
            "write_errors": 0, "alarms": 0}
}
```

- `edges` = 相手ごとの表そのもの。`calls` は依頼（`task.create`）・MCP・枠外の書き込みの件数、`reads` は読み出しの件数
- `src_kind`: `human-ui` / `cli` / `scheduler` / `agent` / `mcp-client` / `client`（名乗ったが分類できない）/ `runner` / `hub` / `unknown`
- `series.*.data[key].bytes[i]` は `start[i]` から `bucket_sec` 秒の量。`by_agent` は多い順に 7 つ + `(other)`

### `GET /api/audit/entries?period=…&src=&dst=&kind=&failed=1&flagged=1&limit=100&offset=0`

新しい順。`kind=task` は `task.*` 全部。

```json
{"period": "24h", "total": 205, "offset": 0, "limit": 100,
 "entries": [{"id": "L1750", "seq": 1750, "origin": "live", "ts": "…Z", "kind": "task.finish",
              "src": "web-ui", "src_kind": "human-ui", "dst": "claude-a", "dst_host": "box-1",
              "via": "http-api", "cred": "write-token", "remote": "127.0.0.1", "verified": 0,
              "run_id": "run_…", "task_id": "task_…", "recipe": "single", "step": "run", "outcome": "ok",
              "req_bytes": null, "req_tokens": 5120, "req_sha256": null,
              "res_bytes": 4210, "res_tokens": 1052, "res_sha256": "…", "cost_usd": 0.12, "duration_ms": 48000,
              "detail": {"exit_code": 0}, "flags": [], "hash": "…"}],
 "kinds": ["…"], "srcs": ["…"], "dsts": ["…"]}
```

`origin` が `backfill` の行は、後から作った行（`id` が `B…`、`hash` は空）。`outcome`: `ok` / `failed` / `refused` / `cancelled` / `started` / `queued` / `claimed` / `requeued` / `alarm`。

### そのほか

| 口 | 返す物 |
|---|---|
| `GET /api/audit/head` | `{seq, hash, rows, first_seq, ts, at}` |
| `GET /api/audit/verify` | `{verify: 最後の検証の結果, head}` |
| `POST /api/audit/verify` `{witness?: [{seq, hash}]}` | 今すぐ検証して `{verify, head}`。`witness` を渡すと `verify.witness = {checked, mismatch: [seq…]}` |
| `GET /api/audit/settings` | `{settings, defaults, min_retention_days, admin_required, permissions}` |
| `POST /api/audit/settings` `{changes: {…}}` | 設定を変える（Web UI からだけ。`HUB_ADMIN_TOKEN` があれば `X-Hub-Admin` ヘッダ） |

行を足す・変える・消す口は無い。

## 過去の分（backfill）

台帳を入れる前の run / task は、ハブの DB に残っている分から作り直せる:

```bash
bin/hub-audit backfill        # 何度走らせてもよい（毎回作り直す）
```

- 作り直した行は鎖の外の別の表（`flow_backfill`）に入り、画面では「後から作った」の印が付く。鎖の検証には入らない（後から作った物は何の証拠にもならない）
- 「誰から」は当時の `created_by` のまま（名乗り）。`task.claim`・MCP・鍵違い・読み出しは作り直せない（DB に残っていない）
- 台帳が既に見た run / task は作らない（二重に数えない）

## 掛かる時間

`PYTHONPATH=. python3 tests/bench_audit.py` で測れる。台帳の行は依頼のスレッドでは作るだけで、鎖につないでファイルへ入れるのは 1 本の書き込みスレッド
（依頼の道は台帳の錠・ディスク・ハッシュの計算を待たない）。読む口は先に書き切りを待つので、画面の数字に書きかけの抜けは出ない。

## 設定（環境変数）

| 変数 | 意味 |
|---|---|
| `HUB_ADMIN_TOKEN` | 設定すると、台帳の設定を変える時にこの鍵が要る。未設定なら `HUB_TOKEN` を持つ者は誰でも変えられる |
| `HUB_CLIENT` / `HUB_PARENT_TASK` | 客の側。`HubClient` がハブへ名乗る名前と、どの task の中から呼んでいるか（ランナーが自動で入れる） |
