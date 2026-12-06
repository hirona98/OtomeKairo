# autonomous_run

## 目的

`autonomous_run` は、観測、能力実行、発話、待機をまたぐ目的単位を保持する上位実行状態である。
単発の `speech / capability_request / pending_intent / noop` は通常判断の結果として残し、複合行動だけを `autonomous_run` に載せる。

## 状態境界

`autonomous_run` は `ongoing_action` の上位状態である。
`autonomous_run` は目的、現在の段階、履歴、待機条件を持つ。
`ongoing_action` は直近 capability 実行の結果待ちを表す短期状態として残す。

1 件の `autonomous_run` は、少なくとも次を持つ。

| 項目 | 役割 |
|------|------|
| `run_id` | run の識別子 |
| `memory_set_id` | 属する記憶集合 |
| `status` | `active / waiting_timer / waiting_result / paused / completed / cancelled` |
| `objective_summary` | run が目指す目的の短い要約 |
| `origin_kind` | run の開始起点 |
| `current_step_summary` | 現在の段階の短い要約 |
| `history_summary` | これまでの実行履歴の短い要約 |
| `next_run_at` | timer 待機の再開時刻 |
| `waiting_request_id` | capability result 待ちの request |
| `pause_reason` | pause 理由 |
| `consecutive_step_count` | 明示待機を挟まず連続して完了した step 数 |
| `cooldown_until` | 20連続 step 後の強制休止中だけ入る再開可能時刻 |
| `created_at / updated_at / completed_at` | lifecycle 時刻 |
| `source_cycle_id` | run を開始した入力サイクル |
| `source_started_at` | 目的の候補を判断した入力サイクルの時刻。相対時刻の固定した起点 |
| `source_commitment_memory_unit_ids` | run の根拠になった commitment memory |
| `periodic_thought_topic_ids` | 着手した活動の `topic_id`。非終端のあいだ、同じ活動を定期思考の候補に出さない。手段の選択には使わない |
| `commitment_resolution` | terminal 時の commitment 更新結果 |

`autonomous_run` は capability request の wire payload に載せない。
`request_id` と `run_id` の紐付けは server 内部記録に保持する。

## commitment 連携

ユーザー依頼から `autonomous_run` を開始した場合、server は run に `source_cycle_id` を保存する。
入力サイクルの記憶統合で active な `commitment` が作成または更新された場合、server はその `memory_unit_id` を `source_commitment_memory_unit_ids` に保存する。
この紐付けは ID によって行い、目的文や発話文の文字列一致で推定しない。

run が `completed` に遷移した場合、server は紐付いた active `commitment` の `commitment_state` を `done` に更新する。
run が `cancelled` に遷移した場合、server は紐付いた active `commitment` の `commitment_state` を `cancelled` に更新する。
terminal 時の発話と terminal 監査イベントは `events` に残し、commitment 更新の evidence に使う。
更新は memory action と revision として記録し、`commitment_resolution` に結果を保持する。

## 判断契約

通常の `decision_generation` は `kind=autonomous_run` を返す。
この decision は run の目的を開始するだけで、次の capability や speech 本文を直接決めない。

`decision.autonomous_run` は次を持つ。

```json
{
  "objective_summary": "発言してからカメラを見て確認する。",
  "initial_step_summary": "最初の一手を判断する。",
  "coordination": {
    "mode": "create_new",
    "target_run_ids": [],
    "reason_summary": "既存 run と独立した新しい目的として開始する。"
  }
}
```

run の次の一手は `autonomous_step_generation` が決める。
step の `current_input` は今回の起動元を表し、timer や結果到着での `sender_kind` と本文は内部入力のまま保持する。その `interaction_context` と `response_target_refs` は run に保存した起点の相互作用と参加者へ対応させ、発話生成・発話記録・実配送と同じ宛先にする。起点入力の相互作用と保存した配送先が一致しない場合は明示的に失敗する。人物の相互作用を持たない run は応答先を持たない。過去の依頼本文を新しい人物発話として扱わず、起点と現在の実行機会は区別する。
人物依頼でも定期思考でも、自己の判断で `autonomous_run` または `capability_request` を選んでよい。server は due な定期思考トピックや MCP 定義から作業を作らない。
会話 follow-up で同じ MCP tool を再実行できないときの残作業の開始は [判断と行動.md](判断と行動.md) を正とする。
`comparison_scope=self_activity` から始まる run の `source_current_input` は、自身の活動用に隔離した current input とする。周期の観測要約入り current input は使わない。
`origin_kind` が `wake` / `background_thinking` で `response_target_refs` が空の step は、前景 `world_state` から `visual_context` を外す。`external_service` など向き側の状態は残す。
MCP tool の連鎖も、他の capability や skill と同じく通常の run step で選ぶ。対象 server への固定や総step数の上限は置かない。連続実行の休止境界は「連続stepクールダウン」を正とする。

## run 調整

`decision_generation` は active / waiting_timer / waiting_result / paused の既存 `autonomous_run` 要約を受け取り、新しい依頼と既存 run の関係を判断する。
新しい目的を開始する `kind=autonomous_run` の `coordination.mode` は `create_new`、`replace_existing` のいずれかである。

既存 run に目的が含まれ、結果待ちやタイマー待機を維持する場合、通常判断は `noop` を選ぶ。`noop` でも既存 run は存続し、結果到着や時刻到来時に server が再開する。

`create_new` は既存 run と独立した目的を開始する。
`replace_existing` は `target_run_ids` の run を `cancelled` にしてから新しい run を開始する。
通常会話からの取消判断は下記「ユーザー割り込み」を正とする。
置換時の活動 ID の継承は [定期思考トピック.md](定期思考トピック.md#due) を正とする。
追加の依頼、タイマー、通知、リマインド、既存 run と並行する一時タスクは `create_new` とする。
既存 run の目的は作成後に変更しない。目的を変える場合は `replace_existing` で新しい run を開始する。

server は `coordination` の契約 shape、対象 run の存在、memory_set、terminal 状態を検証する。
server は既存 run との意味的な近さを文字列一致で判定しない。

## 開始判断と保存

`decision` が新しい目的の開始を決定する。判断には入力サイクルの生活時刻 `time_context`、current input、同じ記憶集合の全非終端 run 要約を渡す。既存 run の目的と実行範囲を意味で比較し、独立した追加目的には `create_new`、指定対象の中核目的の変更には `replace_existing`、既存 run の維持・結果待ち・タイマー待機の継続には `noop` を選ぶ。開始・置換の必要性は `reason_summary` と `coordination.reason_summary` に示す。

依頼に実行時刻がある場合、`decision` は生活時刻を基準に日時と相対時間を照合し、依頼に合う実行時刻を目的へ含める。入力サイクルの起点は `source_started_at` として保存し、各 step もその時刻を相対時間の起点にする。時刻の表現は [時刻モデル.md](時刻モデル.md#llm-へ渡す時刻) を参照する。

定期思考トピックから始める作業の範囲・完了条件、継続観測の必要性・終了または再評価条件も `decision` で確定する。分離した自身の活動判断から始まる run は、判断直後、外向き比較前に [判断と行動.md](判断と行動.md) の目的条件の整合審査を通る。

server は保存直前に契約の形式、参照 ID、対象 run の存在・記憶集合・非終端状態、起点時刻の形式をコードで検証する。検証が通ると、置換対象の終了処理、新規 run の DB 保存、初回 step の順に進む。契約不正や検証失敗は開始サイクルの明示的な失敗として扱う。

監査保存は [デバッグ可能性.md](デバッグ可能性.md) を正とする。

## step 契約

`autonomous_step_generation` は、外へ出す action と run の transition を分けて返す。

```json
{
  "action": {
    "kind": "capability_request",
    "capability_request": {
      "capability_id": "vision.capture",
      "input": {
        "vision_source_id": "vision_source:main_display",
        "mode": "still"
      }
    },
    "speech": null
  },
  "transition": {
    "kind": "continue",
    "next_run_at": null
  },
  "run_update": {
    "current_step_summary": "vision.capture の結果を待つ。",
    "history_summary": "action=capability_request:vision.capture transition=continue"
  }
}
```

`action` は常に `kind / capability_request / speech` の 3 キーを持つ。
`action.kind` は `capability_request / speech / none` のいずれかである。
使わない `capability_request` と `speech` は `null` にする。
`speech` は `reason_code / reason_summary / speech_text` の3キーを持ち、`speech_text` には同じstep生成で作る空でない最終本文を入れる。本文と共有条件の意味境界は [判断と行動](判断と行動.md#発話本文の生成境界) を参照する。
`capability_request.input` は `required_input` と `readiness.input_keys` に対応する入れ子の JSON object とする。
provider schema 上の表し方は [../llm/LLM構造化出力transport.md](../llm/LLM構造化出力transport.md) を正とする。
`transition.kind` は `continue / wait_until / complete / cancel` のいずれかである。
`transition` は `kind / next_run_at` の 2 キーだけを持つ。
`capability_request` action 以外で `wait_until` を使う場合、`next_run_at` を必ず持つ。
`capability_request` action 以外で `wait_until` 以外を使う場合、`next_run_at=null` にする。
`capability_request` action では server が `waiting_result` へ遷移し、`transition.kind` と `next_run_at` を run 遷移には使わない。
`capability_request` action の標準 transition は `kind=continue / next_run_at=null` とする。
`speech` action では `transition.kind=continue` を使わない。継続する場合は `wait_until`、完了する場合は `complete` を使う。
`run_update` は `current_step_summary / history_summary` の 2 キーだけを持つ。
run の `objective_summary` は作成時に固定し、`autonomous_step_generation` は更新しない。
ユーザー起点の開始直後で外向き承諾が自然な場合、`autonomous_step_generation` は `action.kind=speech` と `transition.kind=wait_until` を同時に選ぶ。
固定承諾文は server が生成しない。

## 完了判断と保存

`autonomous_step_generation` が目的の達成を判断し、`transition.kind=complete` を確定する。判断には現在時刻、run の目的・起点入力・判断起点時刻 `source_started_at`・履歴・観測済み capability result を渡す。達成状況は当該 run の実績と今回選ぶ行為から評価し、同じ内容を持つ過去の依頼の完了は、その過去の run の実績として扱う。

相対時刻を含む目的は、固定した判断起点 `source_started_at` と起点入力から解釈し、現在時刻と照合する。`created_at` は run の保存時刻、`next_run_at` は次の実行機会である。開始直後の即時実行は、待機を登録する機会となる。step の生成と発話本文の組み立てには同じ起点情報を使い、server は必須の起点時刻の形式をコードで検証する。

発話自体が目的である run では、今回の speech を完了実績にできる。外界への作用が目的である run では、その run に属する観測済みの実行結果を完了実績とする。`speech + complete` は、今回の発話で伝達目的を果たす場合、または既に得られた実績を報告して閉じる場合に使う。残る外界作用には `capability_request`、観測や時刻の待機には `wait_until` を選ぶ。

server は出力契約と作業の実行可能状態をコードで検証する。発話を配送・イベント保存した後に、完了状態と履歴を `autonomous_runs` へ保存し、約束の更新と終了サイクルの記憶統合へ進む。開始元サイクルへ本文を返す場合は、そのサイクルから発話を配送する。監査保存は [デバッグ可能性.md](デバッグ可能性.md) を正とする。

## capability 連鎖

run 内では、目的に整合する capability 連鎖を許可する。
`vision.capture -> camera.ptz -> vision.capture -> desktop vision.capture` のような連鎖を扱う。
manifest は schema、権限、source 条件、timeout、busy 判定を担当する。
総step数や総観測回数の上限は置かない。

## 連続stepクールダウン

副作用と状態遷移まで成功した `continue` step を `consecutive_step_count` に数える。capability request の `waiting_result` とresult受信は同じstepの完了過程であり、連続回数をリセットしない。`wait_until / complete / cancel` はカウントを0へ戻す。

20回目の連続stepは実行し、21回目の開始前に5分待つ。20回目が capability request 以外なら `waiting_timer` とし、`next_run_at / cooldown_until` を20回目の完了時刻の5分後にする。capability requestなら `waiting_result`を維持し、同じ時刻を `cooldown_until` に保持する。result、timeout、startup時のorphan回復が先に到来した場合は残り時間だけ `waiting_timer` で待ち、到来時点ですでに5分経過していれば追加待機しない。

cooldown中のpauseは `cooldown_until` を保持し、resumeで残り時間を飛ばさない。cooldown終了後は通常の `autonomous_step_generation` で継続、完了、cancelを再評価する。serverがrunを終了させる回数上限ではない。

capability request が timeout した場合、server は該当 run の `waiting_request_id` を消し、timeout 事実を `last_result_context` と `history_summary` に記録する。
pause 中ではない run は、cooldownが残っていなければ `active` に戻して `autonomous_step_generation` の再評価対象にし、残っていれば `waiting_timer` にする。
pause 中の run は `paused` を維持し、再開時にresult待ちまたはtimer待ちを復元する。
timeout 後に再試行、待機、完了、cancel のどれを選ぶかは `autonomous_step_generation` が判断する。

run 内の capability result は、通常の会話 capability result と同じく `capability_result` event として残す。
`mcp.call_tool` の結果は `mcp_result_summary`、対象 server / tool、観測した `observed_person_refs` を event に持つ。
step入力の `observation_context` は server が実行起点と保存済み `result_events` から作る。`step_trigger` は新しい結果受信による `capability_result`、timer到来による `timer`、開始・その他の継続機会の `scheduled`。`result_received_for_this_step` は結果受信が今回の起点かを表す。`latest_result` は最新の受信eventの `event_id / created_at / capability_id / tool_name / age_seconds`、未取得なら `null`。`result_count` は受信event数である。失敗resultも受信実績として含み、成功可否は `observed_result_summaries` と合わせて判断する。

LLM は保持された結果と今回の結果受信を区別し、再観測時刻では目的と最終取得時刻から取得の要否を判断する。取得せず待つ場合は過去の観測に基づく待機理由と次の判断機会を記述する。`run_update` の観測実績はresultのIDと取得時刻に結びつけ、今回の待機判断と区別する。

`last_result_context` は完了後も破棄しない。直近 result の要約と観測人物参照を terminal まで残す。
`run_update.history_summary` は LLM が更新してよい。観測事実は `observed_result_summaries` として追記だけし、上書きしない。
各要約は `capability_id / tool_name / result_status / is_error / summary_text / created_at` を持ち、成功実績と失敗到着を区別できるようにする。
公開の働きかけに返すときは、通知や一覧の短い抜粋だけでなく、その会話の根と流れを見てから返す。未読の有無だけで返信要否を決めない。
空の未読一覧や空の私信は、公開のやり取りが無いことの根拠にしない。自分の投稿や公開の会話履歴を見てから、やり取りの有無を確定する。

run が `completed / cancelled` へ遷移したとき、開始サイクルとは別に完了サイクルの `turn consolidation` を行う。
完了サイクルは開始許可ではなく、誰とどの場で何をしたかを episode と memory に残す。
根拠は terminal 発話、`history_summary`、`observed_result_summaries`、capability result event、`observed_persons` である。
完了サイクルは `1判断サイクル = 1episode` を守る。開始サイクルの episode を書き換えない。続き物である場合だけ `episode_series_id` を引き継ぐ。
記憶化の対象条件は [../memory/記憶更新と再整理.md](../memory/記憶更新と再整理.md#非会話サイクルの記憶化) を正とする。

process startup 時点では capability request の内部照合表が空になる。
このため、`waiting_result` の run と `waiting_request_id` を持つ `paused` run は、再起動前の result を照合できない orphan として扱う。
server は orphan を timeout と同じ再評価可能状態へ戻し、未完了 request で新しい能力実行を塞がない。

## 定期思考トピックから始める作業の範囲

間隔が開いた活動から開始する run は、今回の関与を単位とする。活動の設定は run のあとにも残る。`objective_summary` に今回達成する範囲と完了条件を明示する。状況を見るなら、今回の情報を確認し、応じるか・表現するかを判断して、必要な応対をこの run の中で終える。応じない判断で完了してよい。見えている応対を、次の定期思考まで残さない。活動の設定が続いていても、今回の関与が済めば run を閉じる。

観測してから関与を選ぶ場合、`decision` は今回確認する情報の範囲と取得の区切り、取得結果から選ぶ行動の範囲と回数、観測だけで終える場合も含む終了条件を目的に示す。交流相手や投稿内容は、その範囲内で取得した情報から決められる。この探索の範囲と区切りを開始時に確定し、取得後の行動は得た根拠、その時点の能力と共有条件へ照合する。

会話から開始する run は、依頼を受けたことを外へ返すのが自然なとき、最初の step で短く返してから作業へ進む。伝える目的があるときは、実績を報告する発話で完了する。step の判断と発話には、通常会話と同じ正本から読み出した AffectContext、DriveStateSummary、SelfProfileContext、外界・実行結果から派生した SelfStateContext を渡す。感情を固定の中立値で置き換えない。元の依頼に自己状態と観測の両方が含まれる場合、今回の発話で両方を説明する。この発話は、開始時に残した `origin_interaction_ref` と参加者があるとき、その場へ届く。
人物へ届けた run の発話イベントにも同じ会話場と参加者を保存し、会話履歴から再取得できるようにする。

継続観測が必要な場合、目的には継続する必要性と、終了条件または継続の必要性を再評価する条件を明示する。step はこの条件に照らして継続・完了・中断を判断する。

## 継続監視

期限なし監視、曖昧な期間の見守り、条件付き通知、継続観測は `autonomous_run` の目的として扱う。
run は必要に応じて `vision.capture`、`camera.ptz`、`wait_until`、`speech` を組み合わせる。
次の観測時刻、継続、完了、中断は `autonomous_step_generation` が目的、履歴、現在時刻、能力可否、直近 result から判断する。
server は特定語句の文字列一致で監視間隔や終了時刻へ変換しない。
取消の入力経路と状態遷移は下記「ユーザー割り込み」を正とする。
判断と表現は、現在の全非終端 run と、直近の完了・取消 run 最大5件を `autonomous_run_summaries` として参照する。作業IDと起点、保存済み状態を照合し、終端済みの作業は完了・取消の実績として扱う。人物発話による一時停止は取消ではなく、返答後の再開を伴う。取消完了の根拠は保存済みの実行状態とし、会話中の了解や過去の返答とは区別する。
取消を伴う発話は、今回の判断で保存した取消結果を根拠にする。

## ユーザー割り込み

ユーザー入力開始時、`active` と `waiting_timer` run は `paused` に遷移し、`pause_reason=paused_by_user_interaction` を持つ。
in-flight capability result は受け取る。
ユーザー応答中は、ユーザー起点で開始した最初の step を除き、run の次 step を進めない。
ユーザー応答中に background / capability result 起点の step が完了しても、assistant_message と capability request は送信しない。
ユーザー応答後、`paused_by_user_interaction` の run は再開する。
特定 run の cancel API、`autonomous_run_action.kind=cancel_all`、または会話入口の `autonomous_run_intervention` による取消判断を受けた run は `cancelled` に遷移する。
自然文からの取消は、非終端 run がある人物発話でだけ `autonomous_run_intervention` を1回呼び、停止・撤回・保留の希望、依頼として受け取った前提の訂正を、現在発話・直近会話・各 run の目的と起点から LLM が判断する。全作業の停止なら全件、特定作業なら対象だけを選ぶ。状態の質問、継続希望、別件の相談や対象が曖昧な場合は既存作業を維持する。自発的な関心が残る場合も、取り違えた依頼の実行責務とは分けて次の自己評価で判断する。
入力は `current_input`、`recent_turns`、`time_context`、全非終端 run の `autonomous_runs` と人格文脈とする。出力は `cancel_run_ids` と `reason_summary` の2キーに固定する。対象は提示された run ID の重複しない配列であり、維持する場合は空配列とする。`reason_summary` は現在発話と対象の起点・目的の対応、または対象が未確定である理由を示す。server は自然文を文字列一致で分類しない。
会話の取消判断では、現在の人物発話を起点とすること、全対象の存在・記憶集合・非終端状態を検証してから、run ごとの実行 lock 内で状態を再読込し、取消を保存して紐付く commitment の終端処理を行う。その後に通常の入力解釈と判断へ進み、取消後の run 要約を渡して返答を作る。LLM 判断や検証に失敗した場合は、取消完了の発話を返さずサイクルの明示的な失敗とする。
`autonomous_run_intervention` イベントに取消対象 ID と判断理由を保存する。明示的な `cancel_all` ではこの LLM 判断を省略し、全非終端 run を同じ取消処理へ渡す。
取消済みの run は会話終了時にも再開せず、到着済み・遅着の capability result から次 step を進めない。既に外へ送信した能力実行の作用は、その実行結果として区別する。

## 実行直列化

1 つの run_id に対する step 実行は process-local lock で直列化する。
scheduler と capability result thread が同じ run を同時に実行しない。
step 実行前と LLM 後の副作用直前に run 状態を再読込し、terminal、paused、waiting_result、未到来の waiting_timer に変わっている場合は発話と capability request を行わない。

## inspection

`GET /api/autonomous-runs` は run 一覧を返す。
`/api/status` は run 件数を返す。
`GET /api/inspection/current-state` は active、waiting、paused、terminal の run 要約を返す。
操作 API は pause、resume、cancel を提供する。
少なくとも次を追えるようにする。

- run 内の capability result event
- `observed_result_summaries` と `observed_persons`
- 完了サイクルの `turn consolidation` 成否と episode 参照

## 自律stepの周辺環境

能力結果の元画像は同じ同期stepへ渡し、run/request/eventへ保存しない。timer stepはその時点のsensorを採用する。観測がないstepでは観測解釈を追加せず行動判断へ進む。原観測の前段と隔離条件は [周辺環境](周辺環境.md#能力結果自律作業) を参照する。
