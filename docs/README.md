# OtomeKairo docs

OtomeKairo では、人格設定と記憶を基盤に、その時点の状態や観測を踏まえて判断し、行動する主体を「自己」と呼ぶ。
[人格と記憶](design/foundation/人格と記憶.md) でこの関係を、[アーキテクチャ](design/foundation/アーキテクチャ.md) で入力を受けてから行動し、結果を次の判断に活かすまでの流れを説明する。

処理を実装に沿って追うときは、[LLM 呼び出しシーケンス](design/llm/LLM呼び出しシーケンス.md) で LLM・Embedding API の呼び出し順と DB への保存時点を確認できる。
起動手順と smoke の実行方法は[リポジトリの README](../README.md) にある。

## 構成

現行仕様は `design/` に置く。一つの機能が複数の領域にまたがるときは、確認したい内容ごとに正本を選ぶ。

| 場所 | ここで定めること |
| --- | --- |
| [用語表](用語表.md) | 日本語の正規語、wire/code 表記、避ける表記と使い分け |
| [design/foundation/](design/foundation/) | 全体構成、人格設定、記憶、自己の上位関係 |
| [design/runtime/](design/runtime/) | 判断ループ、状態遷移、[感情モデル](design/runtime/感情モデル.md)、時刻、自律判断、デバッグ |
| [design/configuration/](design/configuration/) | 設定定義、設定変更、人格設定、モデルプリセット |
| [design/llm/](design/llm/) | LLM による判断と補助処理の入出力、検証、失敗時の扱い |
| [design/capability/](design/capability/) | 能力定義、視覚機能、能力由来の source pack |
| [design/audio/](design/audio/) | 音声入出力、VAD、STT、音声起動ワード、話者識別、音声の配送先 |
| [design/integration/](design/integration/) | 外部接点、権限境界、connector 配置、Cocoro 連携、[Agent Skills](design/integration/AgentSkills統合.md) の選択・資料の読み込み・実行権限、Web UI の[設定フォーム](design/integration/WebUI設定フォーム規約.md)と[通常画面](design/integration/WebUI通常画面規約.md)の表示規約 |
| [design/api/](design/api/README.md) | HTTP / WebSocket のパス、メソッド、認証、送受信形式、エラーコード |
| [design/memory/](design/memory/README.md) | 記憶の内部構造、想起、更新、管理の範囲 |
| [design/verification/](design/verification/検証基盤.md) | 検証層、通常検証、重い検証、合否基準 |

記憶や自律行動に関する論文・OSS の概要は[参考資料一覧](reference/参考資料一覧.md)にまとめている。

## 正本の選び方

例えば、センサーの測定値を判断に使うまでには、次の三つの仕様が関わる。

1. [観測入力 API](design/api/観測入力.md) で、センサー報告の形式と受理条件を確認する。
2. [周辺環境](design/runtime/周辺環境.md) で、どの時点の測定値を採用し、何を保存するかを確認する。
3. [入力解釈](design/llm/入力解釈.md) で、測定値を LLM にどう渡し、どのような出力を求めるかを確認する。

仕様を変更するときは、意味規則、状態遷移、上限値、失敗条件の詳細をそれぞれ一つの正本にまとめる。JSON 例はデータの形を示すために使う。
関連する文書では、その場で必要な要点を短く説明し、正本へ直接リンクする。例えば、記憶の設計で感情に触れるときは、記憶との関係を説明し、感情の更新規則は感情モデルに集約する。

## 計画と実装記録

[plans/](plans/) には未実装の計画と、調査・実装・検証の記録を置く。
実装後は仕様を `design/` に反映し、当時の判断理由、検証結果、未確認の範囲を記録に残す。
移転先の案内だけになった文書は、参照元のリンクを正本に付け替えて削除する。

- [周辺環境と入力解釈の実装・検証記録](plans/周辺環境と入力解釈/実装計画.md) では、画像と測定値を一緒に扱う方式の実モデル比較と、撮影元との時計差への対応を追える。
- 短い発話の話者識別は、[原因調査](plans/音声入力と話者識別/2026-11-07_短い発話の識別調査.md) に比較条件と改善案、[実装記録](plans/音声入力と話者識別/実装記録.md) に採用したモデルと再登録の検証結果がある。
- [内部識別子の実装記録](plans/内部識別子/実装記録.md) には、共通連番への統一、記憶 DB の切り替え、稼働後に見つかった問題への対応をまとめた。

## 設計方針

- シンプルさを優先する
- 判断の中心は LLM に置く
- 実行の入口と境界はコード側で明示的に管理する
- 長く残る契約だけ docs に残し、内部フローはコードを正とする
