# event stream

## event/control stream 面

### `GET /api/events/stream`

- 認証: 必要
- 役割: capability 実行要求と観測通知を含む server-driven event / control を WebSocket で配信する

handshake:

- HTTP `GET` で開始する
- `Authorization: Bearer <console_access_token>` を付ける
- `Upgrade: websocket`
- `Sec-WebSocket-Version: 13`
- `Sec-WebSocket-Key: ...`

接続後、client は最初に `hello` を送る。

client -> server:

```json
{
  "type": "hello",
  "client_id": "console-...",
  "client_kind": "cocoro_console",
  "caps": [
    {
      "id": "vision.capture",
      "version": "1"
    },
    {
      "id": "camera.ptz",
      "version": "1"
    },
    {
      "id": "mcp.call_tool",
      "version": "1"
    }
  ],
  "event_subscriptions": [
    "conversation_input",
    "assistant_message",
    "system_notice",
    "assistant_audio",
    "audio_runtime_state"
  ],
  "mcp_servers": [
    {
      "mcp_server_id": "e-stat",
      "transport": "stdio",
      "tools": [
        {
          "name": "search_e_stat_tables",
          "description": "政府統計の統計表をキーワードで検索する",
          "inputSchema": { "type": "object" }
        }
      ]
    }
  ],
  "vision_sources": [
    {
      "vision_source_id": "vision_source:main_display",
      "capability_id": "vision.capture",
      "kind": "desktop",
      "label": "メイン画面",
      "aliases": ["画面", "デスクトップ", "メインモニタ"],
      "default_for": ["visual", "desktop"],
      "required_permissions": ["observe_desktop"]
    },
    {
      "vision_source_id": "vision_source:room_camera",
      "capability_id": "vision.capture",
      "kind": "camera",
      "label": "部屋のカメラ",
      "aliases": ["カメラ", "部屋のカメラ"],
      "default_for": ["visual", "camera"],
      "required_permissions": ["observe_vision", "observe_camera"],
      "source_owner": "self",
      "supported_controls": {
        "camera.ptz": {
          "operations": ["move_up", "move_down", "move_left", "move_right"],
          "amounts": ["small", "medium"]
        }
      }
    }
  ]
}
```

- `client_id` は対象 client の安定識別子である
- `client_kind` は `browser / cocoro_console / otomekairo_audio / capability_connector` のいずれかであり、表示・音声配送先の種類を明示する
- `caps` はその client が現在受けられる capability binding 候補の一覧である
- `event_subscriptions` はその client が受信して処理する server-driven event の一覧である
- `assistant_message` を表示できる client だけが `event_subscriptions` に `assistant_message` を入れる
- 安全境界や運用上の定型通知を表示できる client だけが `event_subscriptions` に `system_notice` を入れる
- `assistant_audio` の直後の binary WAV を再生できる client だけが `event_subscriptions` に `assistant_audio` を入れる
- ユーザー発話を表示できる client は入力元にかかわらず `conversation_input` を入れる
- 音声 runtime を表示できる client だけが `audio_runtime_state` を入れる
- `mcp_servers` は `mcp.call_tool` を実行できる client が接続中 MCP server の許可済み tool catalog を通知する一覧である
- `vision_sources` はその client が `vision.capture` で観測できる視覚 source の一覧である
- capability 識別子は `vision.capture` のような canonical 名を使う
- `version` は server が持つ `CapabilityManifest` の版と照合する
- client は capability manifest を送らない
- 未知の capability id または非対応 version は実行不可として扱う
- `mcp.call_tool` が accepted された client は、`mcp_servers` を必須かつ 1 件以上にする
- `mcp_servers[].mcp_server_id` は接頭辞なしの名前とし、接続中 server 全体で一意にする
- `mcp_servers[].transport` は `stdio / streamable_http` のいずれかとする
- `mcp_servers[].tools[]` は MCP `tools/list` の `name / description / inputSchema` を渡す
- `mcp_servers[].tools` は tool が無い場合に空配列とする
- server は MCP server の有効状態、割当先 `client_id`、transport が hello と一致する場合だけ catalog を登録する
- `mcp_servers` には API key、token、URL、command、env、headers を入れない
- `vision.capture` が accepted された client は、`vision_sources` を必須かつ 1 件以上にする
- `vision.capture` が accepted されない client では、`vision_sources` は省略または空配列にする
- `vision_sources[].vision_source_id` は server 内で一意に扱う
- `vision_sources[].vision_source_id` は `vision_source:` で始める
- `vision_sources[].capability_id` は `vision.capture` と一致させる
- `vision_sources[].kind` は `desktop / camera / virtual` のいずれかにする
- `vision_sources[].required_permissions` は source 固有の権限照合に使う
- `vision_sources[].source_owner` は省略可能であり、`kind=camera` の採用済み source は `self`、`kind=desktop / virtual` は `user_environment` として扱う
- `vision_sources[].supported_controls` は source-targeted action capability の対応操作を表す
- `camera.ptz` を advertised する client は `supported_controls.camera.ptz.operations` と `supported_controls.camera.ptz.amounts` を持つ
- `supported_controls` には credential、内部 URL、機器 API 名、角度を入れない
- `hello.caps` と availability の意味境界は [../capability/capability_manifest.md](../capability/capability_manifest.md) を正とする
- 同じ `client_id` で再接続した場合、server は古い stream session を置き換える

この設計では、client から受ける message は `hello` だけとする。

event type の分類軸は次に固定する。

- `*_request` は server から client への capability 実行要求である
- `conversation_input` は確定したテキストまたは音声のユーザー発話を、購読中の全 client に表示させる通知である
- `assistant_message` は server が生成した assistant 発話を client に表示させる通知である
- `assistant_audio` は server が合成した assistant 発話音声の配送 metadata である
- `audio_runtime_state` は音声 runtime の process-local snapshot を表示させる通知である
- `system_notice` は assistant 発話ではない server 定型通知である
- server は `event_subscriptions` に `assistant_message` を宣言した client だけへ `assistant_message` を送る
- server は `assistant_message` と `conversation_input` を、それぞれを購読する起動中の全 client へ履歴再送なしで配信する
- server は `system_notice` を購読中の全 client へ履歴再送なしで配信する
- server は `audio_output_settings.destination` が示す `client_kind` のうち、`assistant_audio` を購読する起動中の全 client へ同じ合成済み WAV を配信する
- `assistant_message.data.source_kind` は発話生成の起点を示し、event type を増やして起点ごとの発話通知を分けない
- `assistant_message.data.interaction_ref / recipient_person_refs` は人物へ向けた発話の論理配送先を示す
- `source_kind=wake / background_thinking` の周囲への独話は `interaction_ref=null / recipient_person_refs=[]` とする
- 周囲への独話では人物、直近の `interaction_ref`、購読 client を論理配送先として補完しない
- `conversation / capability_result / autonomous_run` と、人物へ向けた `wake` は、非空の `interaction_ref / recipient_person_refs` を持つ
- `interaction_ref` だけ、または `recipient_person_refs` だけを持つ配送形は不正とする
- capability result follow-up の発話通知は `assistant_message` に `source_kind=capability_result`、`request_id`、`capability_id` を入れる
- `wake / background_thinking` の発話通知は `assistant_message` に `source_kind=wake / background_thinking`、`trigger_kind` を入れる

`capability_result` は event type として使わない。capability result そのものは client が `/api/capability/result` へ HTTP POST する payload であり、event stream の発話通知ではない。
`spontaneous_speech` は event type として使わない。自発発話も `assistant_message` に統一し、起点は `source_kind` で表す。
音声入力の状態遷移と配送規則は [../audio/音声入力と話者識別.md](../audio/音声入力と話者識別.md) を正とする。

server -> client の代表例（capability request 1 件と通知系）:

```json
{
  "event_id": 0,
  "type": "vision.capture_request",
  "data": {
    "request_id": "vision_capture_request:...",
    "capability_id": "vision.capture",
    "vision_source_id": "vision_source:main_display",
    "source_kind": "desktop",
    "source_label": "デスクトップ",
    "mode": "still",
    "timeout_ms": 45000,
    "desktop_capture": {
      "capture_target": "primary_screen",
      "idle_timeout_minutes": 10,
      "exclude_patterns": []
    }
  }
}
```

```json
{
  "event_id": 4,
  "type": "system_notice",
  "data": {
    "notice_id": "system_notice:...",
    "created_at": "2026-08-11T12:00:00+09:00",
    "source_kind": "pre_send_check",
    "code": "pre_send_check_withheld",
    "message": "外部送信候補に非公開情報が含まれる可能性があるため、送信しませんでした。",
    "conversation_visible": true,
    "interaction_ref": "interaction:discord:channel-123",
    "recipient_person_refs": ["person:external-123"]
  }
}
```

```json
{
  "event_id": 1,
  "type": "assistant_message",
  "data": {
    "message_id": "chat_message:...",
    "created_at": "2026-03-31T09:00:00+09:00",
    "cycle_id": "cycle:...",
    "source_kind": "capability_result",
    "persona_id": "persona:default",
    "persona_display_name": "初音ミク",
    "request_id": "vision_capture_request:...",
    "capability_id": "vision.capture",
    "interaction_ref": "interaction:discord:channel-123",
    "recipient_person_refs": ["person:external-123"],
    "system_text": "[capability_result] vision.capture",
    "message": "Slack の general チャンネルが視覚前景に見えているよ。"
  }
}
```

```json
{
  "event_id": 2,
  "type": "assistant_audio",
  "data": {
    "delivery_id": "tts_delivery:...",
    "destination": "cocoro_console",
    "cycle_id": "cycle:...",
    "source_kind": "wake",
    "interaction_ref": "interaction:discord:channel-123",
    "recipient_person_refs": ["person:external-123"],
    "status": "succeeded",
    "media_type": "audio/wav",
    "byte_count": 48236,
    "error_code": null,
    "chunk_index": 0,
    "chunk_count": 2,
    "is_final": false
  }
}
```

この JSON message の直後に、`byte_count=48236` の1個の binary WebSocket messageを送る。

```json
{
  "event_id": 3,
  "type": "conversation_input",
  "data": {
    "message_id": "chat_message:...",
    "cycle_id": "cycle:...",
    "created_at": "2026-03-31T09:00:00+09:00",
    "utterance_seq": 18,
    "source_kind": "local_microphone",
    "source_client_id": "microphone-connector-main",
    "message": "おとめ、今日の予定を教えて",
    "interaction_ref": "interaction:voice:direct:550e8400-e29b-41d4-a716-446655440000",
    "speaker_ref": "person:voice:550e8400-e29b-41d4-a716-446655440000",
    "participant_refs": [
      "person:voice:550e8400-e29b-41d4-a716-446655440000"
    ],
    "display_name": "ひろ"
  }
}
```

少なくとも次の event type を持つ。

- capability 実行要求: `vision.capture_request`、`camera.ptz_request`、`mcp.call_tool_request`（payload の正本は [実行連携.md](実行連携.md)）
- `conversation_input`: 確定したユーザー発話を購読 client に表示する
- `assistant_message`: server が生成した assistant 発話を表示する
- `system_notice`: 安全境界と運用上の定型通知を表示する
- `assistant_audio`: 合成結果の metadata と WAV を配送する
- `audio_runtime_state`: 音声 runtime の完全 snapshot（shape は [列挙とinspection.md](列挙とinspection.md) の `runtime_detail.audio_runtime_state` と同じ。差分 event にしない）

`assistant_message.data.source_kind` は `conversation / capability_result / wake / background_thinking / autonomous_run` のいずれかであり、capability result follow-up の場合だけ `request_id / capability_id` を持つ。
`system_notice.data` は `notice_id / created_at / source_kind / code / message / conversation_visible / interaction_ref / recipient_person_refs` を持つ。
`pre_send_check` の notice は candidate、LLM 理由、秘密値を含めない。
起点人物がいる場合だけ `conversation_visible=true` とし、client は assistant message ではなく system message として会話欄にも表示する。
`assistant_message.data.message_id / created_at / message / persona_id / persona_display_name / interaction_ref / recipient_person_refs` は全発話通知で必須とする。
`interaction_ref / recipient_person_refs` は key 自体を省略せず、周囲への独話では値を `null / []` とする。
`persona_id / persona_display_name` はその発話生成で使った人格設定の ID とプリセット名であり、client は受信時の現在設定から再解決しない。
`assistant_message.data.audio_delivery` と HTTP response の `speech.audio_delivery` は `delivery_id / status / error_code` を持つ。
`audio_delivery.status` は `queued / disabled / failed` のいずれかとする。
`queued` のときだけ `delivery_id` を返し、`disabled` のときは `error_code=null`、`failed` のときは `tts_target_unavailable / tts_queue_full` のいずれかを返す。
`assistant_audio.data` は `delivery_id / destination / cycle_id / source_kind / interaction_ref / recipient_person_refs / status / media_type / byte_count / error_code / chunk_index / chunk_count / is_final` を持つ。
`assistant_audio.data.interaction_ref / recipient_person_refs` は対応する `assistant_message` と同じ論理配送形を保持し、周囲への独話では `null / []` とする。
`assistant_audio.data.destination` は保存設定ではなく、その発話で確定した実際の配送先を表す。保存先が `cocoro_console` でも、発話受付時にCocoroConsoleが未接続でOtomeKairoへ配送する場合は `otomekairo` とする。
server は1発話のTTS入力を句読点（`。！？!?`）・改行の文境界で1文ずつのチャンクへ分割し（連続する終端記号と直後の閉じ括弧は同じ文に含め、半角 `!?` は直後がASCII英数字・`_` の場合は区切らない）、FIFO 1 worker で先頭チャンクから順に合成して完了したチャンクから即時配送する。
チャンクの音声合成に成功した場合、server は `status=succeeded / media_type=audio/wav / byte_count>0 / error_code=null`、`chunk_index`（0始まり）、`chunk_count`（総チャンク数）、`is_final`（最終チャンクのみ `true`）を含む JSON message と、その直後の1個の binary messageを同じ送信lock内で配送する。
binary message は RIFF/WAVE の PCM 16-bit または IEEE float 32-bit とし、長さを `byte_count` と一致させる。
チャンクの音声合成に失敗した場合、server は失敗したチャンクについて `status=failed / media_type=null / byte_count=0 / is_final=true` の JSON messageだけを送り、`error_code` を `tts_request_failed / tts_response_invalid / tts_response_too_large` のいずれかにして、同一 `delivery_id` の後続チャンクの合成を打ち切る。
client は `status=succeeded` の `assistant_audio` を受信した場合だけ、直後の binary messageを対応する音声として扱い、受信順で連続再生する。
server は音声合成を1チャンクあたり timeout 60 秒、FIFO 1 worker、queue 上限32件、1チャンクのWAV上限32 MiBで実行し、再試行とengine fallbackを実行しない。
WebSocket送信の期限と切断処理は[共通ルール.md](共通ルール.md#websocket送信境界)を正とする。
VOICEVOX では `voicevox_config.endpoint_url`（優先）と `secondary_endpoint_url`（サブ、空可）を持つ。
server は両 endpoint の HTTP 応答を 10 秒間隔で監視し、健全な1つを選んで合成する。両方健全なら常に優先を使う。
1 delivery 内の全チャンクは開始時に選択した同一 endpoint を使い、合成失敗した endpoint を即 unhealthy にし、**同一 delivery ではもう一方へ掛け直さない**。次の delivery または次のプローブ結果で接続先が切り替わる。
サブが空のときは優先だけを使い、ヘルス監視による切替を行わない。
TTS入力では発話本文先頭の`[face:Joy] / [face:Angry] / [face:Sorrow] / [face:Fun]`を1個だけ除去したうえで文境界ごとに分割し、文字数による切り詰めを行わない。
`assistant_message.data.message` の wire からは顔タグを除去しない。チャット UI での表示除去は各 client の責務であり、Web UI は [../integration/WebUI通常画面規約.md](../integration/WebUI通常画面規約.md) を正とする。
音声合成失敗は先行する発話本文の成功を取り消さない。
`conversation_input.data.message_id / cycle_id / created_at / message / interaction_ref / speaker_ref / participant_refs / display_name / source_kind` は必須とする。`utterance_seq` は音声入力時だけ持つ。
チャット event は保存済み履歴を再送せず、event 発生時に接続・購読中の client だけへ配送する。画像 Data URI は `conversation_input` に含めず、送信元 UI だけがローカル保持して表示する。
音声出力の意味規則は [../audio/音声出力.md](../audio/音声出力.md) を正とする。
capability 実行要求と結果の対応は [実行連携.md](実行連携.md) を正とする。

主な失敗:

| HTTP | `error.code` | 意味 |
|------|--------------|------|
| `400` | `invalid_websocket_upgrade` | `Upgrade: websocket` が不正 |
| `400` | `missing_websocket_key` | `Sec-WebSocket-Key` が無い |
| `400` | `invalid_websocket_version` | `Sec-WebSocket-Version` が `13` ではない |
| `400` | `invalid_event_subscriptions` | `hello.event_subscriptions` が不正 |
