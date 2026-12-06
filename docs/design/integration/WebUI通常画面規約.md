# Web UI 通常画面規約

ブラウザ UI（`/ui/`）の通常画面（設定パネル以外）における見た目とマークアップ規約の正本。  
設定パネルは [WebUI設定フォーム規約.md](WebUI設定フォーム規約.md) を正とする。  
API wire、認可、内部状態の表示内容の意味は [../api/README.md](../api/README.md) を正とする。

## 対象

- topbar（状態メニューを含む）
- いまパネル（`dashboard-panel`。旧称・内部状態）
- チャット（`chat-panel` / messages / bubble）
- composer（マイク入力・テキスト・画像送信）
- statusbar
- notice（一時通知）

設定パネルのフォーム行・fieldset 規約は対象外（色・フォントなどのトークンは共有する）。
ログ専用画面（`/ui/logs`）と判断専用画面（`/ui/cycles`）は対象外とする。色トークンは共有してよいが、専用レイアウトを持つ。
確認面の役割分担（いま / 判断 / ログ）は [../runtime/デバッグ可能性.md](../runtime/デバッグ可能性.md) を正とする。


## 領域と密度

| 領域 | 基本フォント | 備考 |
| --- | --- | --- |
| topbar | `--font-title` / body | ブランドと操作 |
| いま | `--font-secondary` / `--font-micro` | 自己の状態と直近判断の高密度要約。body に無理に揃えない |
| チャット本文 | `--font-body` + `1px` | バルーン本文だけを body よりわずかに大きくし、meta は secondary |
| composer | `--font-body` | 操作帯 |
| statusbar | `--font-secondary` | 接続状態 |
| notice | `--font-body` | 一時通知 |

## いまパネル

- パネル内にタイトル、更新日時、更新ボタン、閉じるボタンは置かない
- 表示の切り替えは確認メニューの「いま」で行う
- 内容は起動時、5秒間隔、会話の出入りのときに取り直す
- 「接続と能力・健全性」を含む各節は、最初から開いた状態にする
- 感情欄には感情ラベル、対象の呼び名、直近の支持件数、更新時刻を表示する。対象名が得られない場合は「対象名未登録」と表示する。取得項目は [状態 inspection](../api/列挙とinspection.md#get-apiinspectioncurrent-state) を参照する。
- 「自分の好みと傾向」節には、`current_state.self_profile` から取得した経験由来の性格傾向（`tendencies`）と自分の好み（`preferences`）を読み取り専用で表示する。編集や削除の操作コントロールは置かない。

## 展開パネル

通常画面の折りたたみは `details.dashboard-section` を使う。  
設定画面の `advanced-settings` と見た目・密度を共有しない。

## 情報面（info surface）

要約や説明の薄い強調枠は info トークンを使う。

- 内部状態の headline: `.dashboard-headline`
- 設定内の説明枠: `.console-info-box`

色は次のトークンを正とする（`:root`）。

| 用途 | トークン |
| --- | --- |
| 情報枠 | `--info-border` / `--info-bg` / `--info-text` |
| 成功 | `--ok` / `--ok-border` / `--ok-bg` |
| 失敗 | `--danger` / `--error-border` / `--error-bg` |
| 待機・処理中 | `--waiting` / `--waiting-border` / `--waiting-bg` |

badge、`.status.processing` / `.status.error` は上記を共有する。

内部状態パネル背景は `--dashboard-bg`、項目区切りは `--item-line` を使う。

## composer

マイク操作行はツールバーであり、設定の `setting-row` にはしない。

- 保存済み入力元を表示し、ブラウザマイク選択時だけWebマイク select を表示する
- 行レイアウトは flex + wrap とし、非表示コントロールが空列を残さない
- マイク ON/OFF は `.mic-toggle`（マイクアイコン、`aria-pressed`）。正本は選択中アバターの `stt.enabled` であり、`audio_runtime_state.stt_enabled` を表示する
- その隣に音声合成 ON/OFF の `.mic-toggle`（スピーカーアイコン、`#toggle-web-tts`）。正本は `tts.enabled` であり、`audio_runtime_state.tts_enabled` を表示する
- `web_microphone` のときだけ STT ON に合わせてブラウザ capture と Web 入力 session を開始する
- 音声状態（停止中・入力中・STT 無効など）は composer 内ではなく statusbar の `#web-microphone-status` に出す
- 通常入力では`normal_activation`に従い、保存済み起動ワードを添えた呼びかけ待ちと、会話受付中を区別する。ダッシュボードでも直近の起動ワード不一致を表示する
- マイク操作行の直下に音声観測行（`.audio-meters`）を置く
  - 入力レベル（`vad.dbfs`）
  - VAD しきい値超過（`vad.probability` と threshold の比較。probability 未取得時は 0.0 として表示）
  - 識別しきい値超過（新しい `last_utterance_result.utterance_seq` を受信してから3秒間だけ `top1_similarity` / `threshold_met` を表示し、その後は 0.0 に戻す）
  - データは `audio_runtime_state` を使い、ブラウザ側で VAD / 話者識別を再計算しない
  - バー表示スケールは直近ピークやしきい値に依存させず固定する
    - 入力レベル: -60 dBFS を 0%、**-12 dBFS を 100%**（超過は clip。数値テキストは実 dBFS）
    - VAD probability / 識別 similarity: **0.0 を 0%、1.0 を 100%**（しきい値はマーカーのみ）
  - 右端のバッジは置かず、数値列は固定幅として桁変化でバー（track）幅を変えない
- テキスト送信まわり: 主操作は既定 `button`（送信）、副操作は `.plain-button`、ファイル選択は `.file-button`

## ボタン

| 種別 | 用途 |
| --- | --- |
| 既定 `button` | 主操作（送信、音声開始、適用など） |
| `.plain-button` | 副操作（更新、削除、中止など） |
| `.file-button` | ファイル選択。plain と同系統 |
| `.icon-button` | topbar / 設定ヘッダのアイコン操作 |
| dashboard 内 button | 高密度用に高さと font を micro 寄せてよい |

## チャット入力の対話人物

意味は [../foundation/人物と相互作用.md](../foundation/人物と相互作用.md) と [../api/人物.md](../api/人物.md) を正とする。

- composer に「対話人物」を置く
- 左は選択専用のプルダウンとする。項目は `GET /ui/api/persons` の全人物（外部アカウントや音声登録状態など判別補助を併記）と「自由入力」
- 「自由入力」を選んだときだけ、右に人物名の入力欄を出す
- 登録済み人物を選んで送信する場合は、その人物の `person_ref`、`display_name`、`direct_interaction_ref`（`interaction:direct:<person_ref>`）を使用する
- 「自由入力」で非空の名前を入力して送信する場合は、`POST /ui/api/persons` で新しい人物を自動登録し、払い出された `person_ref` と `interaction:direct:<person_ref>` で送信する。送信直後からプルダウンと設定画面の「人物・話者」一覧へ新しい人物が表示される
- 自由入力が空のときは送信しない
- 選んだ `person_ref` はブラウザの `localStorage` に残す。未操作または存在しない場合は人物一覧の先頭を選択する
- 対話人物を切り替えたときは、会話欄をクリアして切り替え先人物の `interaction:direct:<person_ref>` の直近履歴を読み直す（自由入力選択時は空にする）

## チャット吹き出し

- person: 右寄せ・アクセント塗り
- assistant: 左寄せ・assistant 色
- system: 左寄せ・枠付き白

役割差のための配色差は維持する。

バルーン周辺の表示は CocoroConsole と同じ配置にする。

- person の `display_name` はバルーン直上に右寄せで表示する
- assistant の `persona_display_name` はその発話バルーン直上に左寄せで表示する
- 時刻は client が表示した時刻を `HH:mm` で表示し、person はバルーン左側、assistant は右側の下端に揃える
- system / error には表示名や時刻を付けない
- 入力元や assistant 発話の起点はバルーン周辺に表示しない
- assistant 本文は表示直前に `[face:...]`（`...` は任意文字列）をすべて除去し、前後の空白を trim する。規則は CocoroConsole の `RemoveFaceTags` と同じ。`assistant_message.data.message` の wire 自体は除去しない

person と assistant の吹き出しは event stream を表示の正本とし、event 発生時に起動・購読中の全 client で同じ順序に追加する。HTTP response から assistant 吹き出しを追加しない。送信画像は `message_id` に対応づけて送信元ブラウザだけが表示し、他 client へ同期しない。system / error の表示は各 UI のローカル通知とする。

初期表示では `GET /api/conversation/history` から現在の `interaction_ref` に属する直近30件を古い順に表示し、取得完了後に event stream の購読を開始する。保存済み画像は存在しないため履歴表示には画像を含めない。過去イベントに表示名が保存されていない場合は空の表示名として扱い、別の現在設定値で補完しない。

HTTP response の `result_kind=noop` は、会話欄に通知を追加せず正常完了として扱う。

HTTP response の `result_kind=capability_request` は会話吹き出しにしない。能力実行の進行は「いま」パネルの結果待ち表示に寄せ、`capability_id` / `request_id` などの内部識別子を会話本文へ出さない。失敗（`internal_failure`）と `system_notice`（`conversation_visible=true`）は従来どおり会話欄に表示してよい。

## 実装対応

- 静的マークアップ: `src/otomekairo/web/static/index.html`
- スタイル: `src/otomekairo/web/static/styles.css`
- 動的生成: `src/otomekairo/web/static/app.js`（dashboard item、message）

見た目や HTML 構造を固定する自動テストは追加しない。配信可否と HTTP / API 境界のテストのみとする。
