# bootstrapと入力

## bootstrap 面

### `GET /api/bootstrap/probe`

- 認証: 不要
- 役割: bootstrap 面へ到達できるかを確認する

response:

```json
{
  "ok": true,
  "data": {
    "bootstrap_available": true,
    "https_required": true,
    "bootstrap_state": "unregistered"
  }
}
```

`bootstrap_state` は次のいずれかを返す。

| 値 | 意味 |
|----|------|
| `unregistered` | `console_access_token` が未発行であり、`acquire-console-access-token` が token を発行する |
| `registered` | `console_access_token` は発行済みであり、通常 API は認証を要求する |

`probe` は token 実値を返さない。

### `GET /api/bootstrap/server-identity`

- 認証: 不要
- 役割: 接続先の安定識別情報を読む

response:

```json
{
  "ok": true,
  "data": {
    "server_id": "server:...",
    "server_display_name": "OtomeKairo",
    "api_version": "0.11.0",
    "bootstrap_state": "unregistered",
    "console_access_token_issued": false
  }
}
```

`server-identity` は接続先識別と bootstrap 状態だけを返す。
`console_access_token_issued` は発行有無を示す boolean であり、token 実値は返さない。

### `POST /api/bootstrap/acquire-console-access-token`

- 認証: 不要
- 役割: CocoroConsoleが通常APIで使用するtokenを取得する
- request body: `{}` とする
- 成功時HTTP status: `200`

response:

```json
{
  "ok": true,
  "data": {
    "console_access_token": "tok_..."
  }
}
```

未発行状態では新しい token を発行し、発行済み状態では既存 token を返す。
同時要求ではすべてのrequestへ同じ tokenを返す。
CocoroConsoleは取得した token を `Connection.json` へ保存する。
保存tokenが未設定または不正な場合、CocoroConsoleは起動時にこのendpointからtokenを取得し直す。
このendpointへ到達できるクライアントはtokenを取得できる。

### `POST /api/bootstrap/reissue-console-access-token`

- 認証: 必要
- 役割: 認証済みの console が現在の token を新しい token へ置き換える
- request body: `{}` とする

response:

```json
{
  "ok": true,
  "data": {
    "console_access_token": "tok_..."
  }
}
```

再発行に成功したら旧 token は失効する。
新 token の実値はこの response だけで返し、ログ、inspection、状態 API には残さない。

## 対話面

### `GET /api/conversation/history`

指定した会話場の保存済み発話を、現在選択中の記憶セットから直近30件返す。
Web UI は初期表示時にこの API を読み終えてから event stream の購読を開始する。

query:

- `interaction_ref`: 必須の非空文字列

response の `messages` は古い順で、各要素に `role / message / created_at / display_name` を持つ。
`role` は `person / assistant` のいずれかである。既存イベントに表示名が保存されていない場合、`display_name` は `null` とする。
会話場は `interaction_ref`、記憶の所属は現在選択中の `memory_set_id` で分離し、別の会話場や記憶セットの発話を混ぜない。

### `POST /api/conversation`

- 認証: 必要
- 役割: 会話入力を受け、会話 1 サイクルを実行する

request:

```json
{
  "message_id": "chat_message:...",
  "text": "こんにちは",
  "images": ["data:image/png;base64,..."],
  "autonomous_run_action": {
    "kind": "cancel_all"
  },
  "interaction_context": {
    "interaction_ref": "interaction:discord:channel-123",
    "speaker_ref": "person:external-123",
    "participants": [
      {
        "person_ref": "person:external-123",
        "display_name": "田中さん"
      }
    ]
  },
  "client_context": {
    "source": "CocoroConsole",
    "source_kind": "user_message",
    "client_id": "console-...",
    "active_app": "Slack",
    "window_title": "general | Slack",
    "locale": "ja-JP"
  }
}
```

- `message_id` は必須で `chat_message:` から始まる送信ごとに一意な値とする
- `text` は必須の文字列
- `autonomous_run_action` は任意とし、全自律実行を明示的に停止する場合だけ `{"kind":"cancel_all"}` を渡す
- 自然文からの作業取消は [autonomous_run.md](../runtime/autonomous_run.md#ユーザー割り込み) の LLM 判断と状態更新に従う
- `interaction_context` は必須の object
- `interaction_context.interaction_ref` は空でない安定参照
- `interaction_context.speaker_ref` は `person:` で始まり、`participants` に含まれる値
- `interaction_context.participants` は初期実装では1件だけを受理する
- `participants[].person_ref` は `person:` で始まる安定参照。`memory.db` の `persons` に存在する場合は登録済みの `display_name` を正本として使用し、未登録の場合は音声未登録の人物として `persons` へ自動登録する
- `participants[].display_name` は敬称を含む完成済みの非空呼び名であり、表示、内部自然文、直接呼称に使用する
- server は `participants[].display_name` に敬称を追加せず、文字列全体を直接呼称として使用する
- `participants[].display_name` は人物同一性、対象選択、配送先の根拠に使用しない
- `images` は任意の画像 Data URI 配列とする。値がないときは省略する
- `images` は最大 1 件とする
- `client_context` は object とする。値がないときは省略する
- 標準の `client_context` には `source / source_kind / client_id / active_app / window_title / locale` を含める。テキスト入力の `source_kind` は `user_message` とする
- `client_context` の任意 field として `social_context_summary / environment_summary / location_summary / external_service_summary / body_state_summary / device_state_summary / schedule_summary` を定義する。いずれも raw payload ではなく短い要約だけを渡す
- server は raw `images` を永続化せず、必要な場合だけ詳細な視覚説明へ変換して shared pipeline と視覚記録へ渡す
- 会話の `images` は `conversation_attachment` として扱い、`vision.capture` の capability result とは結び付けない
- 会話の `images` だけから `world_state.visual_context` を更新しない
- server は上記 summary をそのまま永続化せず、必要な場合だけ `world_state` source pack の補助文脈へ使う
- server は会話入力を `current_input.sender_kind=person`、`sender_ref=<speaker_ref>`、`source_kind=user_message`、`response_target_refs=<participant person_ref群>` として shared pipeline に渡す
- server は人物識別結果を信頼し、認証主体との対応確認となりすまし検出を実行しない
- 会話履歴は `interaction_ref` が一致する event だけから構成する
- 人物発話に対する `speech / noop` の意味判断と validator 境界は [../llm/プロンプト文脈分離方針.md](../llm/プロンプト文脈分離方針.md) を正とする
- server は入力の受理後、判断処理より先に `conversation_input` を全購読 client へ配信する。画像は event に含めず送信元 UI だけが `message_id` で対応づける
- `speech` の表示は HTTP response ではなく全購読 client へ配信する `assistant_message` event を正本とする

response:

```json
{
  "ok": true,
  "data": {
    "cycle_id": "cycle:...",
    "interaction_ref": "interaction:discord:channel-123",
    "recipient_person_refs": ["person:external-123"],
    "result_kind": "speech",
    "speech": {
      "text": "やわらかく穏やかに受け取ったよ。こんにちは",
      "persona_id": "persona:default",
      "persona_display_name": "初音ミク",
      "audio_delivery": {
        "delivery_id": "tts_delivery:...",
        "status": "queued",
        "error_code": null
      }
    },
    "capability_request": null,
    "autonomous_run": null
  }
}
```

`result_kind` は外向きに返す主結果の種別であり、内部 `decision.kind` と常に一致しない。
`result_kind` は次のいずれかを返す。

- `speech`
- `capability_request`
- `noop`
- `internal_failure`

`speech.audio_delivery` は発話本文とは独立した音声配送の受付結果である。
`speech.persona_id / persona_display_name` はその発話生成で使った人格設定を表す。
shape と配送規則は [event_stream.md](event_stream.md) の `assistant_audio` を正とする。
TTS が無効でも `result_kind=speech` と `speech.text` は成功し、`audio_delivery.status=disabled` を返す。
TTS の配送先が接続されていない場合と queue が満杯の場合も発話本文は成功し、`audio_delivery.status=failed` を返す。

内部で `decision.kind=autonomous_run` が選ばれた場合、server は response の `result_kind` として `autonomous_run` を返さない。
会話入力で即時承諾発話を返す場合は `result_kind=speech` とし、`speech` と `autonomous_run` 要約を返す。
承諾発話がなく capability request を開始した場合は `result_kind=capability_request` とする。
承諾発話も capability request もない場合は `result_kind=noop` とする。

```json
{
  "ok": true,
  "data": {
    "cycle_id": "cycle:...",
    "result_kind": "speech",
    "speech": {
      "text": "うん、1分後に声をかけるね。",
      "persona_id": "persona:default",
      "persona_display_name": "初音ミク",
      "audio_delivery": {
        "delivery_id": "tts_delivery:...",
        "status": "queued",
        "error_code": null
      }
    },
    "capability_request": null,
    "autonomous_run": {
      "run_id": "autonomous_run:...",
      "memory_set_id": "memory_set:...",
      "status": "waiting_timer",
      "objective_summary": "1分後に声をかける。",
      "origin_kind": "user_message",
      "current_step_summary": "指定時刻まで待機する。",
      "history_summary": "action=none transition=wait_until",
      "next_run_at": "2026-06-08T01:11:45+09:00",
      "waiting_request_id": null,
      "pause_reason": null,
      "consecutive_step_count": 0,
      "cooldown_until": null,
      "created_at": "2026-06-08T01:10:45+09:00",
      "updated_at": "2026-06-08T01:10:45+09:00",
      "completed_at": null
    }
  }
}
```

`result_kind=capability_request` のとき、server は capability request を `events/stream` へ配送済みであり、response には `capability_request` 要約を返す。
`capability_request` 要約には `request_id`、`capability_id`、`status`、`timeout_ms`、`readiness_digest` を含め、`target_client_id`、資格情報、内部 URL、transport 詳細は含めない。

```json
{
  "ok": true,
  "data": {
    "cycle_id": "cycle:...",
    "result_kind": "capability_request",
    "speech": null,
    "capability_request": {
      "request_id": "vision_capture_request:...",
      "capability_id": "vision.capture",
      "status": "dispatched",
      "timeout_ms": 45000,
      "readiness_digest": {
        "family": "visual_observation",
        "world_state_type": "visual_context",
        "input_keys": ["vision_source_id", "mode"],
        "present_input_keys": ["vision_source_id", "mode"],
        "missing_input_keys": [],
        "input_keys_satisfied": true
      }
    }
  }
}
```

`result_kind=noop`、`result_kind=capability_request`、`result_kind=internal_failure` のとき、`speech` は `null` を返す。
`capability_request` が無い結果では、`capability_request` は `null` を返す。
`autonomous_run` が無い結果では、`autonomous_run` は `null` を返す。

主な失敗:

| HTTP | `error.code` | 意味 |
|------|--------------|------|
| `400` | `invalid_text` | `text` が文字列ではない |
| `400` | `invalid_images` | `images` が配列でない、2 件以上、Data URI でない、または要素が不正 |
| `400` | `invalid_client_context` | `client_context` が object ではない |
| `400` | `invalid_interaction_context` | `interaction_context` が object でない、または未対応fieldを含む |
| `400` | `invalid_autonomous_run_action` | `autonomous_run_action` が契約外 |
| `400` | `invalid_interaction_ref` | `interaction_ref` が空または文字列でない |
| `400` | `invalid_speaker_ref` | `speaker_ref` が無い、または `person:` 形式でない |
| `400` | `invalid_interaction_participants` | `participants` または人物参照が不正 |
| `400` | `invalid_person_display_name` | `participants[].display_name` が無い、空、または文字列でない |
| `400` | `interaction_speaker_not_participant` | `speaker_ref` が `participants` に含まれない |
| `400` | `unsupported_group_interaction` | `participants` が1件ではない |

人物と相互作用の意味境界は [../foundation/人物と相互作用.md](../foundation/人物と相互作用.md) を正とする。

## 自律面

### `POST /api/wake`

- 認証: 必要
- 役割: 外部接点から API起床要求を受け、即時に wake 1 サイクルを実行する

この endpoint は、`message` がある場合は明示的な依頼、ない場合は自律判断の機会を受け付ける。
判断結果として `speech / noop / capability_request` などが返りうる。
定期思考（`wake_policy`）とは別経路であり、間隔 due 判定も思考前観測も使わない。

request の field はすべて任意である。空 object `{}` でも受理する。
依頼本文の意味境界は [自己への依頼](../runtime/自律initiative_loop.md#自己への依頼) を正とする。

#### request サンプル: 自己への伝言依頼

依頼元は人でもソフトウェアでもよい。`client_context.source` には人の名前やソフト名などの送信元ラベルを入れる。

```json
{
  "message": "修正が終了したと伝えてほしい。",
  "client_context": {
    "source": "Codex"
  }
}
```

#### request サンプル1: 簡易起床

手動実行や Console など、「いま一度判断してほしい」だけを伝える場合。

```json
{
  "client_context": {
    "source": "CocoroConsole",
    "client_id": "console-...",
    "active_app": "Slack",
    "window_title": "general | Slack",
    "locale": "ja-JP"
  }
}
```

#### request サンプル2: 参照付き起床

watcher など外部監視が変化を検知し、画像やテキストの参照を判断材料として渡す場合。
snapshot 本体は body に埋め込まず、`reference.uri` で渡す。

```json
{
  "client_context": {
    "source": "tapo_c220_watcher",
    "client_id": "watcher-C220",
    "locale": "ja-JP"
  },
  "reference": {
    "uri": "/tmp/otomekairo-watch/camera/latest.jpg",
    "label": "部屋カメラの変化",
    "reason_summary": "軽量CVが前回との差分を検出した。",
    "content_hint": "image"
  }
}
```

対象人物と会話が確定している場合だけ、各サンプルに `interaction_context` を追加できる。

```json
{
  "interaction_context": {
    "interaction_ref": "interaction:discord:channel-123",
    "participants": [
      {
        "person_ref": "person:external-123",
        "display_name": "田中さん"
      }
    ]
  },
  "client_context": {
    "source": "CocoroConsole",
    "client_id": "console-...",
    "locale": "ja-JP"
  }
}
```

#### request field

- `message` は任意の文字列とし、指定時は空白だけでない本文を必須とする。`null`、空文字列、文字列以外は `400 invalid_wake_message` とする
- `message` は文字数で切らず全文を扱う。本文の受信上限は [共通ルール](共通ルール.md#http受信境界) に従う
- `message` の送信元は `client_context.source` で渡す。`reference` と併用する場合は本文と参照を同じサイクルの判断材料にする
- `client_context` は object とする。値がないときは省略する
- wake でも `client_context` の `source / active_app / window_title / locale` を起床入力の整形に使う
- wake でも `client_context` の `social_context_summary / environment_summary / location_summary / external_service_summary / body_state_summary / device_state_summary / schedule_summary` があれば、`world_state` source pack の補助文脈へ使う
- `interaction_context` は任意とし、wake の論理的な対象人物と会話が確定している場合に渡す
- `interaction_context` を渡す場合、`participants[].display_name` は必須の非空呼び名とする
- wake の `interaction_context.speaker_ref` は省略する。指定する場合は `participants` に含める
- `interaction_context` を渡した wake の応答と非同期処理は、その `interaction_ref / participant person_ref群` を引き継ぐ
- `reference` は object とする。値がないときは省略する
- `reference.uri` は必須文字列であり、ローカルパス、`file://` URL、`http://` URL、`https://` URL を受け付ける。最大長は 2048 文字である
- `reference.label` は参照先の短い名前である。値がないときは `reference.uri` を使う。最大長は 512 文字である
- `reference.reason_summary` は外部監視プロセスが wake を要求した理由の短い要約である。最大長は 512 文字である
- `reference.content_hint` は `auto / image / text` のいずれかである。値がないときは `auto` とする
- server は `reference.uri` を wake サイクル開始時に 1 回だけ解決する
- server は `reference` の PNG、JPEG、GIF、WebP 画像を visual observation として判断へ渡し、視覚記録と `world_state` の候補へ使う
- server は `reference` の UTF-8 テキストをその wake サイクルの判断入力へ一時的に渡す
- server は `reference` の raw text と raw image を cycle trace の `client_context` へ保存しない。trace には `uri / label / reason_summary / content_kind / media_type / byte_count / resolved_at` を保存し、画像理解に成功した場合は `visual_summary_text` も保存する

response:

```json
{
  "ok": true,
  "data": {
    "cycle_id": "cycle:...",
    "interaction_ref": "interaction:discord:channel-123",
    "recipient_person_refs": ["person:external-123"],
    "result_kind": "noop",
    "speech": null
  }
}
```

`result_kind` は次のいずれかを返す。

- `speech`
- `capability_request`
- `noop`
- `internal_failure`

保留意図は内部結果として扱い、外向きには返さない。
そのため、wake で内部的に保留意図が選ばれた場合も、response の `result_kind` は `noop` とする。
capability 実行を開始した場合は、`POST /api/conversation` と同じ `capability_request` 要約を返す。
内部で `decision.kind=autonomous_run` が選ばれた場合も、server は response の `result_kind` として `autonomous_run` を返さない。
外向き発話がない wake で run だけを開始または待機した場合は `result_kind=noop` とし、`autonomous_run` 要約を返す。

`result_kind=noop`、`result_kind=capability_request`、`result_kind=internal_failure` のとき、`speech` は `null` を返す。
`capability_request` が無い結果では、`capability_request` は `null` を返す。
`autonomous_run` が無い結果では、`autonomous_run` は `null` を返す。

#### API起床の挙動

- API起床は `wake_policy.mode` と `wake_policy.interval_seconds` による due 判定を使わず即時に wake 1 サイクルを実行する
- API起床は `wake_policy.observations` を実行しない
- API起床に `reference` がある場合、server は参照先の解決結果を判断根拠として使う
- `reference` の取得結果が 5 MiB を超える場合、server は `413 wake_reference_too_large` を返す
- `reference` のテキストが 64 KiB を超える場合、server は `413 wake_reference_too_large` を返す
- `reference.uri` を読み取れない場合、server は `502 wake_reference_unavailable` を返す
- `reference` の内容が画像または UTF-8 テキストとして扱えない場合、server は `415 unsupported_wake_reference_content` を返す
- server は wake 入力を `current_input.sender_kind=system`、`source_kind=wake` として shared pipeline に渡す
- `interaction_context` がある場合は参加人物参照を `response_target_refs` に使い、無い場合は空配列とする
- 再評価時刻に達した保留意図があれば再評価し、必要なら `speech` を返す
- capability request は dispatch 時点の向きを request record の `source_current_input` に保存し、capability result の `response_target_refs` は `source_current_input.response_target_refs` を引き継ぐ
- 人物発話から始まった capability result の判断では、shared pipeline の `current_input` は起点の人物発話である。結果本文は到着として `capability_result_context` と作業記録へ入れる。意味境界は [../llm/プロンプト文脈分離方針.md](../llm/プロンプト文脈分離方針.md) を正とする
- `source_current_input.response_target_refs=空配列` の capability result は内部観測結果として扱い、実効判断を `noop` に正規化し、assistant message を送信しない
- `source_current_input.response_target_refs=<current person_ref>` の capability request は request record に外向き応答先 client を内部保存し、follow-up capability request へ引き継ぐ
- capability result follow-up の assistant message は、capability result を返した client ではなく request record の外向き応答先 client へ送る
- `wake` の判断で `camera.ptz` を dispatch した場合も同じ `source_current_input` を保存し、result follow-up から同じ camera source の `vision.capture` を内部観測として発行できる
- `reference` 由来の visual observation は wake 判断へ渡す。`change_state=first_seen / changed` は前景候補として扱い、発話可否は観測差分だけで決めず判断全体の意味判断で比較する
- API起床は定期思考の `last_wake_at` を更新しない。視覚 wakeup は定期思考の代替ではない
- 観測説明と意味上の変化は [入力解釈](../llm/入力解釈.md) の `observation_interpretations` を正とする。signature は runtime 追跡用の診断値として扱う

#### 定期思考との関係

server 内の定期思考スケジューラも、同じ wake 1 サイクルを内部的に使う。
ただし次の点で API起床と分ける。

- スケジューラは `wake_policy.mode / interval_seconds` で開始時刻を決め、定期思考は `wake_policy.observations` を思考前観測に使う
- 定期思考は `current_input.sender_kind=system`、`source_kind=background_thinking`、空の `response_target_refs` として shared pipeline に渡す
- 思考前観測、interval 消費、再試行待ちの正本は [状態と設定.md](状態と設定.md) の `wake_policy` と [../runtime/自律initiative_loop.md](../runtime/自律initiative_loop.md) とする
- visual observation の判断への渡し方の詳細は [../runtime/判断と行動.md](../runtime/判断と行動.md) と [../capability/視覚機能.md](../capability/視覚機能.md) を正とする

#### WebUI からの単発定期思考

`POST /ui/api/background-thinking/run-once` はブラウザ UI 専用の内部 endpoint である。server が保持する `console_access_token` で認可し、ブラウザへ token を渡さない。request body は空の JSON object `{}` とし、余分な field は `400 unsupported_background_thinking_run_fields` で拒否する。成功時は `200` と共通 envelope で定期思考1サイクルの結果を返す。会話サイクルと競合した場合は `result_kind=skipped`、`reason_code=foreground_cycle_active` を返す。開始条件と間隔の意味は [状態と設定.md](状態と設定.md) を正とする。

主な失敗:

| HTTP | `error.code` | 意味 |
|------|--------------|------|
| `400` | `invalid_wake_message` | 指定した `message` が空白だけ、空、`null`、または文字列以外 |
| `400` | `invalid_client_context` | `client_context` が object ではない |
| `400` | `invalid_interaction_context` | `interaction_context` が object でない、または未対応fieldを含む |
| `400` | `invalid_interaction_ref` | `interaction_ref` が空または文字列でない |
| `400` | `invalid_speaker_ref` | 指定した `speaker_ref` が `person:` 形式でない |
| `400` | `invalid_interaction_participants` | `participants` または人物参照が不正 |
| `400` | `invalid_person_display_name` | `participants[].display_name` が無い、空、または文字列でない |
| `400` | `interaction_speaker_not_participant` | 指定した `speaker_ref` が `participants` に含まれない |
| `400` | `unsupported_group_interaction` | `participants` が1件ではない |
| `400` | `invalid_wake_reference` | `reference` の形式が不正 |
| `413` | `wake_reference_too_large` | `reference` の取得結果が大きすぎる |
| `415` | `unsupported_wake_reference_content` | `reference` の内容が画像または UTF-8 テキストとして扱えない |
| `502` | `wake_reference_unavailable` | `reference.uri` を読み取れない |
