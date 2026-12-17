# レシピ（Recipes）とリーグ

レシピは hub 側に置かれた**決定論的なオーケストレーション**。誰に何を投げ、どの順で突き合わせるかを、AI ではなく小さな状態機械が進める。賢さ（プロンプトの中身・判断）は各エージェントと、MCP を呼ぶ Claude Code セッションに任せ、hub は「手順」だけを持つ。

関連: [architecture](architecture.md)（用語・Task のライフサイクル）／[mcp-and-cli](mcp-and-cli.md)（呼び方）／[api](api.md)（`POST /api/runs`）／[development](development.md#レシピを追加する)（レシピの追加）

- 実装: [`agent_hub/recipes.py`](../agent_hub/recipes.py)（`Orchestrator`）と [`agent_hub/league.py`](../agent_hub/league.py)（採点・配役）。
- 状態は `run.state`（`{"phase": ...}` ほか）に持ち、各 task は `step`（`solve` / `review` / `synthesize` …）で区別する。
- 進行のトリガは `Orchestrator.on_task_finished`。**その run の queued / running な task が 1 つも無くなった瞬間だけ**、`_advance_<recipe>` が次フェーズを起こす（= フェーズ内の全 task が揃うまで待つ）。同時完了で二重に進まないよう `store.lock` を握って check-and-advance する。

一覧:

| recipe | フェーズ遷移 | 用途 |
|---|---|---|
| `single` | `run` → `finished` | 1 エージェントに 1 task |
| `parallel` | `run` →（`review` →）`finished` | 同じ課題を N 人に投げて並べる（2 人以上なら匿名相互採点） |
| `review_panel` | （`plan` →）`solve` → `review` → `synthesize` → `finished` | 分散して解く → 匿名で相互レビュー → 統合 |
| `team` | `plan` → `work` → `integrate` → `review` → `finalize` → `finished` | 分担して 1 つの成果物を協力して作る |

### 全レシピ共通の spec キー（任意）

| キー | 説明 |
|---|---|
| `workdir` | 作業ディレクトリ（**task を実行する Runner マシン上のパス**） |
| `models` | `{"<agent>": "opus"}` のようなエージェント別モデル上書き（task の `meta.model` になる） |
| `category` | リーグのカテゴリ。省略時は `league.guess_category(prompt)` で推定 |
| `notify` | 通知方針 `always`（既定）/ `on_failure` / `on_report`。[architecture](architecture.md#通知) |
| `parent_run` | UI の「続きを頼む」が付ける元 run の ID。`GET /api/runs?parent=` で辿れる |
| `schedule_id` | 定期ミッションから起動された run に hub が付ける |

`project` / `title` は spec ではなく `POST /api/runs` のトップレベル。

---

## single

1 エージェントに 1 task を投げ、その結果を run のサマリにするだけ。レシピというより「台帳に載る単発ディスパッチ」。

**spec**

| キー | 必須 | 説明 |
|---|---|---|
| `prompt` | ✔ | 課題文 |
| `agent` | ✔ | 実行するエージェント名 |
| `label` | | UI 表示ラベル（省略時はエージェント名） |
| `resume_session` | | 前回セッションを継続する場合のセッション ID（`claude` 種別のみ有効。UI の「続きを頼む」が付ける） |

**フェーズ遷移**

```
create_run(state={phase:"run"})
  └─ task(step="run", agent)         ← 1 task だけ
        │ finish
        ▼
_advance_single: task.done ? run.done : run.failed   → state.phase="finished"
```

**失敗条件**: その task が `done` 以外（`failed` / `cancelled`）なら run も `failed`。summary には結果（先頭 8000 字）が入る。

---

## parallel

同じプロンプトを複数エージェントに同時に投げ、全回答を横並びにする。統合（synthesize）は**しない**。`review` が有効（既定 `true`）でエージェントが 2 人以上なら、回答後に**匿名の相互採点**だけ行う。

**spec**

| キー | 必須 | 説明 |
|---|---|---|
| `prompt` | ✔ | 課題文 |
| `agents` | ✔ | 実行するエージェント名の配列 |
| `review` | | 既定 `true`。`agents` が 2 人以上のとき匿名相互採点を挟む |

> CLI（`hubctl parallel`）と MCP（`parallel`）は `review` を渡さないので既定の `true`。採点をしたくない run は HTTP で `review: false` を渡す。

**フェーズ遷移**

```
create_run(state={phase:"run"})
  ├─ review 有効 & agents>=2 → state に aliases(A,B,C…) と category を付与
  └─ task(step="run", agent) × N

── 全 run task 完了 ──▶ _advance_parallel
  phase=="run" かつ aliases あり & 成功>=2:
      phase="review"、各エージェントが「自分以外」を匿名採点する
      review task × N を発行（REVIEW_PROMPT / step="review"）
  phase=="review":
      各 review の JSON スコアを task.meta["review"] に格納 → league.tally
      run.done、summary=全回答の連結、state.results に採点結果
  （review 無効 or agents<2 or 成功<2 の場合）:
      1 つでも成功していれば run.done、無ければ run.failed
```

**失敗条件**: 成功回答が 2 未満だと review フェーズに進めず、そのまま全回答を並べて `done`（成功 0 なら `failed`）。`review_panel` と違って `_fail` で中止はしない。

**リーグ表**: 採点まで進んだ parallel run（`state.results` あり）は `review_panel` と同じく leaderboard に集計される。採点なしで終わった run は対象外。

---

## review_panel

「分散 → 三者評価 → 統合」。各 solver が**独立に**解き、匿名化された他者の回答を相互レビューして採点し、synthesizer が全部を読んで最終回答を作る。

**spec**

| キー | 必須 | 説明 |
|---|---|---|
| `prompt` | ✔ | 課題文 |
| `solvers` | ✔ | 解くエージェント（**2 人以上必須**） |
| `reviewers` | | レビュー担当（既定 = `solvers`） |
| `synthesizer` | | 統合担当（既定 = `solvers[0]`） |
| `angles` | | solver 別の担当視点 `{"<agent>": "<視点>"}`。手動指定するとその通りに配役 |
| `auto_angles` | | `true` かつ `angles` が空なら、planner が自動配役する `plan` フェーズを先に挟む。**MCP 経由の既定は `true`**、HTTP 直接と CLI は未指定（= 配役なし） |
| `planner` | | 配役するエージェント（既定 = `synthesizer`） |

**フェーズ遷移**

```
create_run(state={phase:"solve", aliases:{A:solver1,…}, category:推定})

(auto_angles かつ angles 未指定のときだけ) phase="plan"
  └─ task(step="plan", planner)  … PLAN_PROMPT で参加者プロフィールから担当視点を割り当て
        │ 完了
        ▼  parse_json_block(..,"angles") → state.angles、phase="solve"

phase="solve":
  各 solver に SOLVE_PROMPT（+ 担当視点があれば追記）→ task(step="solve") × N
  ── 全 solve 完了 ──▶
      成功 solve < 2  → _fail「2つ以上の回答が得られなかった」
      成功 solve >= 2 → 自己申告カテゴリの多数決で category 確定、phase="review"

phase="review":
  各 reviewer に「自分以外の匿名回答」を採点させる REVIEW_PROMPT → task(step="review")
  （回答は記号 A/B/C… に匿名化。誰の回答かは伏せる）
  ── 全 review 完了 ──▶
      各 review の JSON スコアを parse_scores → task.meta["review"]、phase="synthesize"

phase="synthesize":
  synthesizer に SYNTH_PROMPT（全回答 + 全レビュー）→ task(step="synthesize")
  ── 完了 ──▶ league.tally で成績集計、run.done、summary=最終回答、state.results に成績
      失敗 → _fail「統合に失敗」
```

**各フェーズのプロンプト契約**（`recipes.py` の定数）

- `SOLVE_PROMPT`: 冒頭行に `カテゴリ: <algorithm|robotics|…|other>`、末尾に `## 結論`（レビューはこの結論だけを読む）。
- `REVIEW_PROMPT`: 各回答に「正しさ／自分との差分／スコア 1-10」。末尾に `## 総評` と、必ず ```json {"scores": {"A": 7, ...}, "best": "A"}``` を 1 つ。
- `SYNTH_PROMPT`: `## 最終回答` / `## 判断の根拠` / `## 残る不確実性`、末尾に ```json {"adopted": ["A","C"]}```（採用した回答の記号）。

**失敗条件**

- solver が 2 人未満（spec 検証時に `ValueError` → API は 400）。
- solve フェーズで成功回答が 2 未満 → run `failed`。
- synthesize task が失敗 → run `failed`。
- review の JSON が取れない reviewer は採点に寄与しないだけで、run は止まらない（`parse_scores` が `None` を返すと無視）。

### auto_angles（自動配役）

`auto_angles: true` かつ `angles` が空のとき、solve の前に `plan` フェーズが入る。planner は `_profiles()` が組む**参加者プロフィール**（各エージェントの持ち味 `TRAITS` ＋ リーグ表の実績）を読み、「同じ視点を重複させず、合わせると課題全体を覆う」担当視点を JSON で返す:

```json
{"angles": {"claude-aspa1": "実装とファイル構造を精読して...", "codex-aspa1": "実際にビルド/実行して...", "kimi-aspa1": "全ログを俯瞰して..."}}
```

hub はこれを各 solver の SOLVE_PROMPT に「あなたの担当視点」として注ぎ、分担して解かせる。JSON が取れなければ**視点なし**で通常の solve に落ちる（run は止めない）。ファイルを読めない `api` 系エージェントには、推論・懐疑・外部知識の役割が割り当てられるよう PLAN_PROMPT で促す。

---

## team

分担して**1 つの成果物**を協力して作る。リーダーが仕事を分解して各メンバーに割り当て、全員が並行で自分のパートを作り、integrator が統合、全員がレビュー、integrator が最終版を仕上げる。MCP の説明にあるとおり「何かを一緒に作る」ときの既定。

**spec**

| キー | 必須 | 説明 |
|---|---|---|
| `prompt` | ✔ | 仕事全体 |
| `members` | ✔ | メンバー（**2 人以上必須**） |
| `integrator` | | 統合＆仕上げ担当（既定 = `members[0]`） |
| `planner` | | 分担を決める担当（既定 = `integrator`。HTTP のみ。MCP の `team` には無い） |
| `reviewers` | | レビュー担当（既定 = `members`） |

**フェーズ遷移**

```
plan      : planner が TEAM_PLAN_PROMPT で担当を分解 → JSON {"assignments":{...},"integration_hint":".."}
            割り当てが無いメンバーには「自分が最も貢献できる部分を選べ」の既定文
   ▼
work      : 各メンバーが TEAM_WORK_PROMPT で自分の担当を作る（末尾 ## 成果物、担当外の気づきは ## 申し送り）
            成功 0 → _fail「全メンバーの作業が失敗」
   ▼
integrate : integrator が TEAM_INTEGRATE_PROMPT で全成果物を 1 つに統合（## 統合成果物 / ## 統合メモ）
            失敗 → _fail「統合に失敗」
   ▼
review    : reviewers が TEAM_REVIEW_PROMPT で統合物を採点 → JSON {"score":1-10,"issues":[...]}
            平均を state.review_avg に
   ▼
finalize  : integrator が TEAM_FINALIZE_PROMPT でレビューを反映した最終版（## 最終成果物 / ## 反映記録）
            成功 → run.done、summary=最終成果物、state.work_times に各人の作業時間
            失敗 → _fail「仕上げに失敗」
```

**review_panel との違い**: review_panel は「同じ課題を全員が解いて**勝敗を採点**」、team は「仕事を**分担**して 1 つを作り、成果物を採点」。team の採点はリーグ表には入らない（対象は review_panel / parallel）。

**失敗条件**: メンバー 2 人未満（`ValueError`）、work 全滅、integrate 失敗、finalize 失敗。

---

## リーグ（採点・配役）— `league.py`

匿名相互採点の成績を積み上げ、次の配役に活かす仕組み。

### 匿名化と採点

- **`make_aliases(agents)`**: solver を与えられた順に `A, B, C…` に対応づける。レビューではこの記号だけを見せ、誰の回答か（どの AI か）を伏せる。
- **`parse_scores(text)`**: レビュー本文の ```json {"scores":{"A":7,"B":4},"best":"A"}``` を取り出し、各スコアを 1〜10 にクランプ。`best` 未指定なら最高得点の記号で補完。
- **`parse_category` / `parse_adopted`**: 回答冒頭の `カテゴリ:` 行、統合の `{"adopted":[...]}` を拾う。
- **`parse_json_block(text, key)`**: ```json フェンス／地の文いずれからも、`key` を含む**最後の**バランスした JSON を拾う堅牢パーサ（team の `assignments` / `score`、通知の `notify` も同じ）。
- **`guess_category(prompt)`**: キーワード数でカテゴリ（`algorithm` / `robotics` / `debugging` / `design` / `docs` / `math` / `data` / `web` / `infra` / `other`）を推定。

### 集計 — `tally(run, tasks)`

1 つの run を、エージェント別の成績に畳む（レシピから呼ばれ `state.results` に保存）:

| フィールド | 意味 |
|---|---|
| `avg` | 受け取った採点の平均（**自己採点は除外**） |
| `n` | 受けた採点の件数 |
| `best` | 他者に「best」と選ばれた回数 |
| `adopted` | synthesizer に採用されたか（bool。parallel には synthesize が無いので常に false） |
| `time` | solve / run task の所要秒（`meta.duration_s`） |

### リーグ表 — `leaderboard(runs)`

**`done` かつ recipe が `review_panel` または `parallel`** の run を横断し、`state.results` から `agent → category → {avg, n, best, adopted, runs, time}` を作る（`all` バケット付き）。`avg` は件数 `n` で重み付けした加重平均（`Σ(avg·n) / Σn`）。`team` / `single` は集計対象外。`GET /api/leaderboard`・MCP `leaderboard`・UI の「成績」がこれ。

### 配役の推薦 — `recommend(board, category, online, k=3)`

課題カテゴリに対し、リーグ表からソルバー `k` 人 ＋ synthesizer を選ぶ（`/api/recommend`・MCP `recommend_agents`・UI の「✨ おすすめの顔ぶれ」）:

```
score(name) = (そのカテゴリの avg、無ければ all、無ければ 5.0)
              + 0.5 × best 回数
              + 0.7 × adopted 回数
```

1. `online`（`fake` 除く）を score 降順に並べる。
2. **まずベンダー／種別 (`kind`) が異なる順に採る**（Claude・Codex・Kimi… の視点を散らす）。
3. `k` に満たなければ残りを score 順で埋める。
4. synthesizer は選ばれた中の最初の `claude` / `codex` / `kimi`（＝ファイル・コマンドを扱える統合役）。

返り値: `{"category", "solvers":[...], "synthesizer", "reason": {name: score}}`。

---

## 実例: SLAM のループクロージャ調査を review_panel で

課題: **aspa-navigation（AGX Thor + Mid-360 LiDAR）で SLAM のループクロージャが時々失敗し、地図がずれる。原因を切り分けて直したい。**（`robotics` カテゴリ）

### 1. 配役を決める（任意）

```bash
# MCP: recommend_agents / HTTP: POST /api/recommend
curl -s -XPOST http://<hub>:8765/api/recommend \
  -H "Authorization: Bearer $HUB_TOKEN" -H 'Content-Type: application/json' \
  -d '{"prompt":"SLAM のループクロージャが時々失敗して地図がずれる。原因切り分けと修正案。","category":"robotics","k":3}'
```

```jsonc
{"recommend": {
  "category": "robotics",
  "solvers": ["claude-aspa1", "codex-aspa1", "kimi-aspa1"],  // 種別が散るよう選ばれる
  "synthesizer": "claude-aspa1",
  "reason": {"claude-aspa1": 8.1, "codex-aspa1": 7.4, "kimi-aspa1": 6.9}
}}
```

### 2. review_panel を起動

Claude Code に話しかける（MCP。`auto_angles` は既定で on）:

> SLAM のループクロージャが失敗する件、`review_panel` で claude-aspa1, codex-aspa1, kimi-aspa1 に解かせて相互レビューさせて。workdir は /home/aspa1/aspa-navigation。

同等の CLI（配役なし）:

```bash
bin/hubctl panel "aspa-navigation の SLAM でループクロージャが時々失敗し地図がずれる。原因を切り分けて修正案を出して。" \
  --solvers claude-aspa1,codex-aspa1,kimi-aspa1 \
  --workdir /home/aspa1/aspa-navigation
```

同等の HTTP（自動配役あり）:

```bash
curl -s -XPOST http://<hub>:8765/api/runs -H "Authorization: Bearer $HUB_TOKEN" -H 'Content-Type: application/json' -d '{
  "recipe": "review_panel", "project": "aspa-navigation", "title": "SLAM loop closure",
  "spec": {
    "prompt": "aspa-navigation の SLAM でループクロージャが時々失敗し地図がずれる。原因を切り分けて修正案を出して。",
    "solvers": ["claude-aspa1","codex-aspa1","kimi-aspa1"],
    "synthesizer": "claude-aspa1", "auto_angles": true,
    "workdir": "/home/aspa1/aspa-navigation",
    "models": {"claude-aspa1": "opus"}
  }}'
```

### 3. フェーズが自動で進む

**plan（auto_angles 時）** — planner がプロフィールから担当視点を割り当て:

```json
{"angles": {
  "claude-aspa1": "launch/params と TF ツリー・時刻同期を精読。odom→map の外れ値除去とループ検出閾値を実装面から",
  "codex-aspa1":  "実際に bag を再生してループ検出のスコア分布を計測。パラメータを振って再現条件を特定",
  "kimi-aspa1":   "長時間ログ全体を俯瞰し、失敗フレームの共通要因（速度・回転・特徴量欠乏）を横断抽出"
}}
```

**solve** — 3 者が独立に解き、各自の冒頭に `カテゴリ: robotics`、末尾に `## 結論`。hub は回答を **A / B / C** に匿名化する。

**review** — 各 reviewer が「自分以外」を採点。例えば codex-aspa1（= 回答 B）の提出:

```json
{"scores": {"A": 8, "C": 6}, "best": "A"}
```

自己採点は tally で除外され、3 者ぶんの採点が集まる。

**synthesize** — synthesizer が全回答＋全レビューを読み、最終回答（`## 最終回答` / `## 判断の根拠` / `## 残る不確実性`）と採用記号:

```json
{"adopted": ["A", "C"]}
```

### 4. 成績が残る

`state.results`（`tally` の出力）と hub メッセージ:

```
匿名審査 完了。成績: claude-aspa1: 8.0点/2件 ★最良1 ✔採用, codex-aspa1: 7.0点/2件, kimi-aspa1: 6.0点/2件 ✔採用
```

この run が done になると `leaderboard` の `robotics` バケットに積まれ、次回 `recommend(..., "robotics")` の布陣選びに反映される。

### 結果の取得

```bash
bin/hubctl run <run_id> --results          # 最終回答＋各 task の本文
bin/hubctl transcript <task_id>            # 個別 task の全やりとり
# Web UI: http://<hub>:8765/runs/<run_id> → 「エージェント別（全過程）」で solve / review / synthesize を横並び
```

---

## どのレシピを使うか

- **大きい仕事を手分けして 1 つの成果物にしたい** → `team`（分担 → 統合 → レビュー → 仕上げ）。
- **答えを 1 つに集約したい／質を上げたい** → `review_panel`（相互レビューで誤りを削り、統合で最良を合成）。
- **複数の視点をただ並べて自分で選びたい** → `parallel`（統合しない。採点だけ）。
- **単発で 1 人に投げるだけ** → `single`（`dispatch`）。
- **腕の立つ布陣を実績から選びたい** → `recommend_agents` → `review_panel`。
