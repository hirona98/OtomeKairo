# Web UI 設定フォーム規約

ブラウザ UI（`/ui/`）の設定パネルにおける見た目とマークアップ規約の正本。
API wire、認可、設定の意味境界は [../api/README.md](../api/README.md) と設定系 design 文書を正とする。

## 対象

- 設定パネル（`settings-panel` 配下の各 `tab-page`）
- 設定パネル内で JS が動的生成する行・展開パネル
- Agent Skills タブの source 定義と runtime 読込状態

対象外（トークン共有は可、レイアウト規約は別）:

- チャット本文・composer
- 内部状態ダッシュボード（`dashboard-panel`）

通常画面の見た目規約は [WebUI通常画面規約.md](WebUI通常画面規約.md) を正とする。

## 会話カテゴリのタブ構成

- 「人物・話者」タブには、人物の名前、外部アカウント確認、話者識別、人物の統合を置く
- 「音声認識・出力」タブには、音声認識、マイク、音声出力の順にまとめて置く
- サイドナビゲーションと狭い画面用のページ選択に、同じタブ名と並び順を使う

## 人物と話者識別の編集

「人物・話者」タブは、上部の `.selector-row` に `GET /ui/api/persons` の全人物の選択と追加・変更・削除を置き、区切り線の下に枠外の「記憶に使う名前」行（外部アカウントが紐づく人物では閲覧専用の「外部アカウント」行も併置）、その下に「話者識別」と「人物の統合」の設定グループを置く。追加・変更・削除・統合は各ボタンから即時に反映する。

話者識別は、選択中の人物に対応する一人だけの登録状態、音声登録・再登録、登録解除を表示する。初回登録・再登録とも選択中人物の `person_ref` を直接対象とする。人物の切り替えに合わせて対象を切り替える。識別しきい値と識別メータは共通設定として同じグループ内に置く。

人物の統合は、選択中の人物（統合先）へ別の人物（統合元）の記憶・会話履歴・外部アカウント・声紋をまとめる操作を置く。双方に声紋登録がある場合だけ残す声紋の選択欄を表示する。

登録操作の補足には、登録中の進捗、発話時間と区切り方、操作できない理由を表示する。
保存済みの登録model IDが現在の話者model IDと異なる場合は、登録状態に再登録が必要であることを表示し、補足に再登録の案内を出す。
通常の登録可能な待機中は補足行を非表示にする。

## コンポーネント階層

リストボックスで項目を選び、その項目の名前を編集する画面は次の順を基本とする。名前はプリセット名、表示名、名前のいずれかである。カメラタブの配置は [思考前観測の設定配置](#思考前観測の設定配置) に従う。

```
.tab-page
  ├── .selector-row           # select + 追加 / 複製 / 削除
  ├── hr.settings-separator
  ├── .setting-row            # 選択中項目の名前。fieldset では囲まない
  └── fieldset.settings-group
        ├── legend
        └── .settings-list
              ├── .setting-row
              ├── .checkbox-field
              └── details.advanced-settings
```

- リストボックスの直下に `hr.settings-separator` を置き、その次に選択中項目の名前を `.setting-row` で置く
- その名前は `fieldset` で囲まない
- 枠外の名前行は、直下のグループ内の入力と左端を揃える。左右はグループの枠線と内側余白と同じだけ内側に置く
- 設定をまとめる節は、1ページ1節でも `fieldset.settings-group` と `legend` で囲む。デスクトップタブとカメラタブは [思考前観測の設定配置](#思考前観測の設定配置) に従う
- 単独のチェック項目は、枠外の `.settings-list` 直下に置ける

## 項目名と入力の配置

標準は左ラベル・右入力の `.setting-row` とする。

| 用途 | マークアップ |
| --- | --- |
| 通常フィールド | `.setting-row`。左に `label`（for 付き）、右に input / select / 複合コントロール |
| 複数行・ヒント付き | `.setting-row` + 右列に `.console-control-with-hint` |
| 入力列の下に置く単独の説明 | `.field-hint.field-hint-indent`。左端はラベル幅に列間の空きを足した入力列の位置 |
| VAD・識別の観測枠 | `.audio-meters.audio-meters-settings`。左端は入力列に揃える |
| boolean | `.checkbox-field`（`.settings-list` 直下。左ラベル列には載せない） |
| 単位付き数値 | 右列に `.inline-suffix-control` |
| 詳細・一覧の折りたたみ | `details.advanced-settings` |

すべての `.setting-row` は上端を基準に配置する。左のラベルは `--control-height` を最小の高さとする領域の中央に揃え、右列の先頭の入力・選択欄・ボタンに対応させる。説明文や複数行入力、一覧は右列の下へ伸ばす。狭い画面で1列に並べるときはラベルの最小高さを解除する。

禁止（設定画面）:

- 上ラベル積み上げの `.form-grid`
- `label` の子に input を入れて縦積みする配置（グローバル `label` スタイルと衝突するため）
- 設定画面用に別見た目の `details` クラスを増やすこと

ラベル文言は「項目名:」を基本とする。

ラベル列幅は `--setting-label-width`（既定 170px）。狭い画面では1列化する。

## 入力幅

入力の横幅は種別クラスで指定する。未指定は右列いっぱい（full）とする。

| クラス | 用途 | 値 |
| --- | --- | --- |
| `.field-width-peek` | APIキーなど、値は保持したまま先頭だけ見せたい入力 | `width: var(--field-width-peek)`（約 4.5em） |
| `.field-width-short` | 整数、秒、ポート、次元、閾値 | `width: var(--field-width-short)`（96px） |
| `.field-width-medium` | プリセット名、表示名、短い ID | `max-width: var(--field-width-medium)`（320px） |
| `.field-width-long` | モデル名、ホスト、コマンド | `max-width: var(--field-width-long)`（480px） |
| `.field-width-full` | URL、パス、textarea、広い select | 右列 100%（既定） |

`.inline-suffix-control` 内の数値入力は short 相当とする。

APIキー入力は `type="password"` で伏せず、通常のテキスト入力 + `.field-width-peek` にする。
値そのものは切り捨てず、横幅だけで先頭付近だけが見えるようにする。


## 展開パネル

設定画面内の折りたたみは `details.advanced-settings` のみを使う。

- TTS 詳細設定
- API 説明の各ドキュメント節

本文がコードや長文の場合は内側に用途別クラス（例: `.api-doc-body`）を置いてよいが、外側の枠・summary 見た目は `advanced-settings` に統一する。

内部状態ダッシュボードの `.dashboard-section` は本規約の対象外。

## バリエーションと disabled

設定項目の出し分けは次の 2 種に分ける。

| 種別 | 扱い | 例 |
| --- | --- | --- |
| 相互排他の接続方式（同一画面に両系統を並べる場合） | 非選択側を `disabled`（表示は残す） | MCP の `stdio` 専用（command / args / cwd / env）と `streamable_http` 専用（URL / headers） |
| エンジン切替でパネルごと入れ替える場合 | 非選択側を `hidden` | TTS エンジンパネル |
| 親チェックに依存する子項目 | 親が off のとき子を `disabled`（値は state に保持し、触れなくする） | プライバシーチェック用モデルの詳細項目 |

- コレクション 0 件時は選択、名前行、編集領域、削除を disabled にし、追加だけ残す。編集 fieldset または編集行には `data-collection-editor` を付ける
- 読込状態など閲覧専用の枠は `data-collection-editor` を付けず、0 件時も操作可能にする
- 接続クライアント ID などシステム固定値は input を `disabled` で表示する（カメラ・MCP と同じ）

## 思考前観測の設定配置

- サイドナビゲーションと狭い画面用のページ選択の「接続」で、「カメラ」の直後に「センサ」を置く
- カメラ、センサ、MCP、プライバシーチェックの各タブの最上部に「GitHub版のみ使用可能」と表示する
- デスクトップタブは、枠外の `.settings-list` に「デスクトップを観測する」、取得範囲、アイドル時スキップ、スキップタイトルパターンを順に並べる。スキップタイトルパターンの入力欄の下に有効となる取得範囲を表示する
- 取得範囲、アイドル時スキップ、スキップタイトルパターンは端末選択から独立した共通取得方針として編集する。設定値と保存 API の正本は [../api/状態と設定.md](../api/状態と設定.md#デスクトップ取得方針) とする
- カメラタブは、選択欄と区切り線の下の枠外の `.settings-list` に、選択中カメラの表示名、「このカメラを使用する」のチェック項目、接続情報と固定 ID を並べる。その下に「カメラモーション」の設定グループを置く。プルダウンの切り替え時は接続とモーションの編集内容を下書きへ戻し、選択先カメラの全設定を表示する
- 定期思考と定期思考トピックの間隔は画面上で分単位とし、保存APIには秒へ換算した正の整数を送る。秒単位の既存値も分へ換算して表示する。
- 定期思考タブには定期思考の有効化、通常間隔、照度連動の有効化、「暗い時の定期思考間隔」「暗いと判定する照度」「明るいと判定する照度」、発話頻度、単発実行を置く
- 定期思考の照度設定は環境センサーの `illuminance` channelを参照し、センサタブと同じ照度の目安を表示する

思考前観測の意味境界は [../capability/視覚機能.md](../capability/視覚機能.md) を正とする。

## 環境センサーの設定

「接続」の「センサ」タブでは、登録済みの `sensor_source:pico_environment` を直接編集する。初回から保存済みの設定を表示する。未登録時はその状態を表示し、設定欄を無効にする。

「センサー全体を使用する」と取得間隔を共通の設定グループに置く。温度・湿度・照度・CO₂は独立した `fieldset.settings-group` に分け、それぞれの「測定値を使用する」、急変通知の有効化、比較する時間差、閾値を編集する。全体や項目ごとの使用をオフにしても、各設定値を保持し、編集できる。照度とCO₂には単位、代表例、目安となる範囲、出典リンクを表示し、急変の差と測定値そのものを区別できるようにする。使用状態と測定報告の契約は [観測入力 API](../api/観測入力.md#設定-apiconfigenvironmenteditor-state) を参照する。

## 定期思考の単発実行

定期思考タブの「単発実行」は、保存済み設定を使う独立した操作として表示する。押下時からブラウザで3秒を数え、経過後に [単発定期思考 API](../api/bootstrapと入力.md#webui-からの単発定期思考) へ1回だけ要求する。待機中と要求処理中はボタンを無効化し、待機中は残り秒数、終了時は結果または失敗を表示する。設定パネルを閉じても、ページが開いているあいだは開始済みのカウントを続ける。


## フォント

設定画面の文字サイズは次のトークンだけを使う。

| トークン | 値 | 用途 |
| --- | --- | --- |
| `--font-title` | 20px | アプリブランド（topbar） |
| `--font-heading` | 16px | 設定ヘッダ |
| `--font-nav-category` | 14px | 設定ナビのカテゴリ見出し |
| `--font-body` | 12px | 本文、ボタン、legend、summary |
| `--label-size` | body と同じ | 項目ラベル |
| `--field-size` | body と同じ | 入力文字 |
| `--font-secondary` | 11px | 補助が必要な場合のみ |
| `--font-micro` | 10px | ダッシュボード高密度用。設定画面では使わない |

設定画面で 9px や legend 専用の中途半端なサイズをハードコードしない。
差が必要な場合は font-weight でつける。

## 実装対応

- 静的マークアップ: `src/otomekairo/web/static/index.html`
- スタイル: `src/otomekairo/web/static/styles.css`
- 動的生成: `src/otomekairo/web/static/app.js`

見た目や HTML 構造を固定する自動テストは追加しない。配信可否と HTTP / API 境界のテストのみとする。


## 照度・CO₂の参考情報の出典

設定画面の目安は測定値を理解するための補足とし、入力の上限・下限や急変判定に流用しない。表示本文の実装は `sensorReferenceHint` に集約する。

- 照度の代表例：[Vishay Ambient Light Sensors - Circuit and Window Design](https://wwwlegacy.vishay.com/docs/84154/appnotesensors.pdf) の Typical Illuminance Values
- 大気中CO₂の参考値：[気象庁・大気中二酸化炭素濃度の経年変化](https://www.data.jma.go.jp/ghg/kanshi/ghgp/co2_trend.html)
- 室内換気の目安：[厚生労働省・効果的な換気のポイント](https://jsite.mhlw.go.jp/ishikawa-roudoukyoku/content/contents/001210542.pdf)
