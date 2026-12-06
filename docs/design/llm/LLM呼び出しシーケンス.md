# LLM 呼び出しシーケンス

この文書は、**LLM・Embedding の API を呼ぶ順序と、その前後で DB に保存するタイミング**を実装から追うための見取り図である。
まず図 1 を読むと、通常会話の入力から、判断、記憶の保存、結果返却までを一続きに追える。
能力実行と自律作業の分岐は図 2〜4、結果返却と独立して進む記憶整理は図 5〜6、追加の再送・修復は図 7 に示す。
意味境界、入出力契約、失敗条件の詳細は各節の正本文書を参照する。
図は実モデルを使う経路を示す。

共通観測の契約と各入口の前段順序は [周辺環境](../runtime/周辺環境.md)、生成契約は [入力解釈](入力解釈.md) を正とする。

## 図の読み方

- 時間は上から下へ進む。参加者は、処理、生成 API、Embedding API、記憶 DB を基本とし、必要な図だけプライバシーチェック API を加える。
- API への実線の矢印 1 本は、通常成功時の API 呼び出し 1 回を表す。ラベルは日本語の用途と実装上の `operation` 名である。内部関数の呼び出しや、API 内での推論過程は表さない。
- API の戻り矢印は受信結果を表す。その結果をコード側で検証・正規化し、採用できる場合に後続処理へ進む。再送・修復が起きる位置は図 7 を参照する。
- DB への「保存」と、その戻りの「保存完了」が永続化の位置である。同一トランザクションの対象はまとめ、別の保存処理は矢印を分ける。複数の保存を一括で取り消すトランザクションは表していない。
- DB は共通の記憶 DB（`memory.db`）。生成 API は選択中の `selected_model_preset_id`、プライバシーチェック API は `pre_send_check_model_preset_id`、Embedding API は選択中の記憶集合の `embedding` 設定を使う。
- 参照だけの DB アクセスは必要な箇所へ集約する。状態取得に伴う有効期限の整理や補助登録は、その段階の注記にまとめる。参照欠損の修復は DB 更新として示す。
- `opt` は条件付き処理、`alt` は分岐、`loop` は対象ごと・試行ごとの繰り返しを表す。別図の参照区間や、配送、時刻到来、結果返却などの境目は `Note` に記す。

## 図 1: 通常会話 — 入力から記憶保存・結果返却まで

入口は `handle_conversation()`。発話を選ぶ通常成功経路を基本とし、別の行動を選んだ場合の接続位置も示す。
**世界状態・活動状態は行動判断前に保存し、会話イベントは判断後、エピソード・長期記憶は記憶の解釈とコード側の検証後に保存する。**
発話のリアルタイム配信（EventStream・TTS）はサイクル保存の直後に開始し、同期の記憶統合と後処理ジョブの保存を終えてからサイクル結果を返す。

```mermaid
sequenceDiagram
    participant C as OtomeKairo の処理
    participant L as 生成 API
    participant E as Embedding API
    participant D as 記憶 DB

    Note over C,D: 人物発話を受信
    C->>D: 直近会話・現在の作業を参照
    D-->>C: 判断前の文脈
    opt 進行中の自律作業を一時停止する
        loop 対象の作業ごと
            C->>D: 作業の一時停止を保存（autonomous_runs）
            D-->>C: 保存完了
        end
    end

    opt 非終端 run があり、明示的な cancel_all ではない
        C->>L: 会話による既存作業の取消対象を選別<br>（autonomous_run_intervention）
        L-->>C: 取消対象と判断理由
        loop 取消対象の作業ごと
            C->>D: 作業の取消を保存（autonomous_runs）
            D-->>C: 保存完了
            Note over C,D: 図 4 の終端処理で約束と記憶を更新
        end
        C->>D: 取消判断の監査を保存（events）
        D-->>C: 保存完了
    end

    Note over C,D: 1. 観測取得・資料と最新センサー報告のsnapshot確定
    C->>L: 会話・元画像・測定値を統合解釈（input_interpretation）
    L-->>C: 想起方針・回答根拠契約・観測説明と変化
    C->>D: 視覚記録・sensor eventを一取引で保存

    Note over C,D: 2. 状態更新と想起・回答根拠取得（並行実行）
    par 世界状態・活動状態の更新
        Note over C,D: 現在状態の取得時には、期限切れの失効も DB に反映する
        opt 空でない人物発話がある
            C->>L: 世界状態に使う本人報告を選別<br>（world_state_source_selection）
            L-->>C: 更新根拠となる報告
        end
        opt 観測要約・能力結果・状態更新の根拠のいずれかがある
            C->>L: 世界状態を生成<br>（world_state）
            L-->>C: 状態候補と根拠判定
            C->>D: 世界状態の更新・置換・失効を保存（world_states）
            D-->>C: 保存完了
        end
        opt 活動状態の生成対象がある
            C->>L: 活動状態を生成<br>（activity_state）
            L-->>C: 活動候補と根拠判定
            C->>D: 活動状態の更新・失効を保存（activity_states）
            D-->>C: 保存完了
        end
    and 想起と回答根拠の取得
        C->>D: 記憶・エピソード候補を参照
        D-->>C: 想起候補
        opt 関連検索のクエリがある
            C->>D: 過去の視覚記録と索引の状態を参照
            D-->>C: 埋め込みが不足・変更された記録
            loop 検索クエリと視覚索引の不足・変更分をまとめたバッチごと
                C->>E: 検索クエリ・過去の視覚記録を埋め込み
                E-->>C: 各入力のベクトル
                opt バッチに索引更新対象がある
                    C->>D: 視覚記録のベクトル索引を保存<br>（visual_observation_vector_entries など）
                    D-->>C: 保存完了
                end
            end
            C->>D: 記憶・エピソード・過去の視覚記録を意味検索
            D-->>C: 関連する想起候補
        end
        C->>D: 関係索引・同じ対象の記憶・記憶間リンクを参照
        D-->>C: 追加候補と支持・矛盾・由来
        opt 想起候補または競合がある
            C->>L: 想起候補と採用順を選別<br>（recall_pack_selection）
            L-->>C: 採用する記憶・エピソード
        end
        opt 根拠イベントの参照を確認・修復する
            C->>D: 根拠を取得し、欠損参照の修復と監査を保存
            D-->>C: 根拠と修復結果（更新があれば保存完了）
        end
        Note over C,D: 原文・日時・視覚記録など必要な根拠を集め、回答根拠を解決
    end

    Note over C,D: 3. 更新済み状態と想起から判断材料を組み立てる
    opt Skill 一覧がある
        C->>L: 使用する Skill を選別<br>（agent_skill_selection）
        L-->>C: 採用する Skill
        loop 未確認の関連 Skill・資料を追加で選ぶ間
            C->>L: 追加資料を選別<br>（agent_skill_material_selection）
            L-->>C: 追加で読む資料
        end
    end
    opt 共有条件の確認に使う出所イベントの参照を修復する
        C->>D: 出所を取得し、欠損参照の修復と監査を保存
        D-->>C: 出所と修復結果（更新があれば保存完了）
    end
    C->>L: 行動・共有範囲・最終本文を生成<br>（decision）
    L-->>C: 判断と発話本文（speech_text）
    Note over C,D: 能力実行を選ぶ場合は図 2<br>自律作業を選ぶ場合は図 4 をこの位置で実行

    Note over C,D: 4. 判断サイクルの保存
    opt 保留意図を選んだ場合
        Note over C,D: 候補をメモリ上に保持。要約は次のサイクル記録へ含める
    end
    C->>D: 入出力イベント・検索履歴・サイクル要約・追跡情報を保存
    D-->>C: 保存完了（events・retrieval_runs・cycle_summaries<br>・cycle_traces（観測記録は前段で確定済み））
    Note over C,D: 会話参加者の登録も、この区間で別途保存<br>（entity_registry・entity_aliases）
    opt 発話する場合
        Note over C,D: EventStream への発話配信と音声合成（TTS）をここで開始
    end

    Note over C,D: 5. 同期の記憶統合（consolidate_turn）
    C->>L: 保存する経験・記憶・約束遷移・感情・関心・訂正を解釈<br>（memory_interpretation）
    L-->>C: エピソード・記憶候補・約束状態遷移・感情・関心更新・訂正選定
    Note over C,D: コードで出力形式・参照・数値範囲を検証<br>訂正と約束状態遷移の後に通常更新を組み立てる
    loop 構造条件を通った意味比較の入力バッチごと
        C->>E: 候補群と未キャッシュの比較対象を一括で埋め込み
        E-->>C: 比較用ベクトル
    end
    C->>D: エピソード・訂正・約束遷移・通常の記憶更新・revision<br>・記憶間リンク・感情・mood・関心を保存
    D-->>C: 保存完了（episodes・memory_units・revisions<br>・memory_links・episode_affects・mood_state・interest_states）
    opt 人物・対象の登録を更新する
        C->>D: 記憶からの人物・対象の登録を保存（entity_registry など）
        D-->>C: 保存完了
    end
    C->>D: 同期統合結果を追跡情報へ保存（cycle_traces）
    D-->>C: 保存完了
    C->>D: 後処理ジョブを保存（memory_postprocess_jobs）
    D-->>C: 保存完了
    Note over C,D: ジョブを実行待ちに登録<br>この時点から図 5 が独立して進められる
    Note over C,D: サイクル結果を返却（発話する場合は生成済みの本文を返す）
```

`input_interpretation` は、観測説明・意味上の変化・想起方針・回答根拠契約を 1 回で返す。同期の記憶統合も `memory_interpretation` の **1 回の生成 API** で、記憶の採否、約束の状態遷移、エピソード、感情、関心の更新、訂正対象を決める。出力の形式・参照・数値範囲はコードで検証する。
保存前の意味比較に使う Embedding と、保存後に検索索引へ反映する Embedding［図 5］は別の呼び出しである。
意味比較の対象条件は [記憶更新の比較キー](../memory/記憶更新と再整理.md#比較キー)、検索入力の一括化は [意味検索用索引](../memory/想起と判断.md#意味検索用索引)、バッチ実行単位は [LLM補助契約共通](LLM補助契約共通.md#embedding-のバッチ実行) を参照する。
思考前観測と人物報告は、統合入力解釈後の同じ状態更新段階へ集める。画像取得ごと、想起後に同じ状態生成を繰り返さない。
非空の人物発話は `world_state_source_selection` へ渡す。状態報告が空で、原観測・能力結果などの根拠もなければ世界状態の生成を省く。生成結果が0件になる場合とは区別する。活動状態も既存の対象条件で同じ前段に更新する。


実装: [会話入口](../../../src/otomekairo/service/input/cycle.py)、[入力パイプライン](../../../src/otomekairo/service/input/pipeline.py)、[サイクル保存](../../../src/otomekairo/service/input/trace_persist.py)、[記憶統合](../../../src/otomekairo/memory/consolidator.py)、[記憶処理の確定](../../../src/otomekairo/service/memory.py)。
契約: [想起と判断](../memory/想起と判断.md)、[世界状態](../runtime/world_state.md)、[活動状態](../runtime/activity_state.md)、[視覚入力のパイプライン統合](../capability/vision_capture画像意味理解.md#パイプライン統合)、[記憶更新と再整理](../memory/記憶更新と再整理.md)。

## 図 2: 能力実行 — プライバシーチェックと結果到着後

入口は判断または自律 step が返した `capability_request`。
**プライバシーチェックを通った後、実行目的・使用能力・結果待ち状態を `ongoing_actions` に保存してから要求を配送する。**
要求そのものの受付待ちはメモリ上に保持する。サイクルの要求要約・監査情報は、呼び出し元の記録保存時に残る。

```mermaid
sequenceDiagram
    participant C as OtomeKairo の処理
    participant L as 生成 API
    participant P as プライバシーチェック API
    participant D as 記憶 DB

    Note over C,D: 能力定義・権限・接続・入力形式を検証
    loop 初回候補と、見送り後に別案を実行する場合（最大2候補）
        opt MCP かつプライバシーチェックが有効
            alt 既知の秘密値に一致
                Note over C,P: API を呼ばず送信を見送る（withhold）
            else LLM で確認する
                C->>P: 最終引数の送信可否を判定<br>（pre_send_check）
                P-->>C: allow または withhold
            end
        end
        alt 実行を許可できる
            C->>D: 実行目的・使用能力・結果待ち状態を保存<br>（ongoing_actions）
            D-->>C: 保存完了
            Note over C,D: 要求をメモリ上に保持して配送<br>呼び出し元のサイクル保存へ戻る［図 1・4］
        else 外部送信を見送る
            opt 最初の見送りで、通常サイクルの再判断を行う
                C->>L: 見送り理由を添えて別案を判断<br>（decision）
                L-->>C: 別の能力要求、発話、または noop など
            end
            Note over C,D: 別の能力要求も同じチェックを通す<br>再度見送りなら送信せず終了
        else チェック生成・検証が失敗
            Note over C,D: 明示失敗として呼び出し元へ。失敗の保存は図 7
        end
    end

    Note over C,D: 後で能力結果が到着（要求受付とは別の処理機会）
    opt 保存済みの行動が結果到着時も有効
        C->>D: 結果処理中の行動へ更新・保存（ongoing_actions）
        D-->>C: 保存完了
    end
    Note over C,D: 結果画像を共通観測へ収集し、図 1 の統合解釈へ渡す
    alt 通常の能力要求の結果
        Note over C,D: 図 1 の入力解釈・状態更新・想起<br>・判断・出力の選択まで実行
        opt 先行する行動の継続・終了を反映する
            C->>D: 行動の状態を更新・保存（ongoing_actions）
            D-->>C: 保存完了
        end
        Note over C,D: 図 1 のサイクル保存へ<br>記憶統合の対象なら同期統合とジョブ保存も実行
    else 自律作業に属する結果
        C->>L: 世界状態を生成<br>（world_state）
        L-->>C: 状態候補と根拠判定
        C->>D: 世界状態の更新を保存（world_states）
        D-->>C: 保存完了
        C->>D: 能力結果イベントを保存（events）
        D-->>C: 保存完了
        Note over C,D: 観測された人物の登録も、この位置で別途保存する
        C->>D: 結果・履歴・再開状態を作業へ保存（autonomous_runs）
        D-->>C: 保存完了
        Note over C,D: 図 4 の次の step へ
    end
```

自律 step の送信見送りでは、`decision` の代わりに `autonomous_step` を再生成する。
図 2 の通常判断・自律 step からの要求では、現在の能力定義はいずれも `ongoing_actions` を保存する。結果を待っている目的と使用能力を、結果処理や後続判断で参照するためである。
思考前観測はその場で取得結果を待ち、得られた観測を図 1 の入力解釈と判断へ直接引き継ぐ。

実装: [能力実行](../../../src/otomekairo/service/capability.py)、[通常の結果サイクル](../../../src/otomekairo/service/spontaneous/capability_cycle.py)、[自律作業の結果処理](../../../src/otomekairo/service/autonomous_run.py)。
契約: [プライバシーチェック](pre_send_check.md)、[状態モデル](../runtime/状態モデル.md)、[自律作業](../runtime/autonomous_run.md)。

## 図 3: 自律判断 — 入口判定と分離判断

入口は `wake` または定期思考の `background_thinking`。
**判断へ進む前の選別 API と、行動判断を分離する場合の追加 API** を示す。
通常サイクルと共通の想起・状態生成・保存は、図 1 の該当区間を参照する。

```mermaid
sequenceDiagram
    participant C as OtomeKairo の処理
    participant L as 生成 API
    participant E as Embedding API
    participant D as 記憶 DB

    Note over C,D: wake または background_thinking。時刻・実行条件をコードで確認
    opt wake の参照画像がある
        Note over C,D: 参照画像を資料としてsnapshotへ追加
    end
    opt 評価可能な保留意図候補がある
        C->>L: 保留意図を選別<br>（pending_intent_selection）
        L-->>C: 候補1件、または none
    end
    opt 定期思考の観測が有効
        Note over C,D: 有効な画像を取得し、資料・最新sensorをsnapshotへまとめる
    end
    Note over C,D: 図 1 の統合入力解釈・観測保存・状態更新を一度実行<br>（background_thinking 中に前景サイクルが待機に入った場合は段階境界で協調中断）
    opt 選択済み候補・直接の入口がなく、入口審査の材料がある
        C->>L: 自律判断へ進む入口を審査<br>（initiative_entry_check）
        L-->>C: 入口判定
    end
    alt 判断へ進む
        Note over C,D: 保持済みの入力解釈結果で想起・Skill 選別へ進む
        alt 自身の活動を分離して比較する
            par 自身の活動（隔離入力で実行）
                Note over C,D: 隔離した活動用入力で<br>図 1 の入力解釈・想起・Skill 選別を実行
                C->>L: 自身の活動を判断<br>（decision:self_activity）
                L-->>C: 自身の活動の判断
                opt 自律作業を選んだ
                    C->>L: 目的と主根拠の整合を審査<br>（autonomous_activity_alignment_review）
                    L-->>C: allow または reject
                    opt 不整合のため1回だけ再判断する
                        C->>L: 審査理由を添えて自身の活動を再判断<br>（decision:self_activity）
                        L-->>C: 再判断結果
                        opt 再び自律作業を選んだ
                            C->>L: 整合を再審査<br>（autonomous_activity_alignment_review）
                            L-->>C: allow または reject
                        end
                    end
                end
            and 対人発話（周辺環境込みで並行実行）
                C->>L: 対人発話を判断<br>（decision:outward_speech）
                L-->>C: 対人判断と、発話する場合の最終本文
            end
            Note over C,D: 両系統の完了と整合審査の通過を確認して次へ進む
        else 共通の判断を使う
            C->>L: 行動・最終本文を生成<br>（decision）
            L-->>C: 判断と発話本文
        end
        Note over C,D: 能力実行・自律作業を選べば図 2・4 を実行
    else 今回は判断へ進む入口がない
        Note over C,D: 行動判断 API を呼ばず noop を確定
    end
    Note over C,D: 図 1 のサイクル保存<br>記憶統合の対象なら同期統合とジョブ保存も実行
    Note over C,D: サイクル結果を返却・配送
```

再判断後も整合審査に通らなければ、対人判断を採用せず明示失敗とする。
非会話サイクルの記憶統合の実行条件は [記憶更新と再整理](../memory/記憶更新と再整理.md) を正とする。

実装: [起床サイクル](../../../src/otomekairo/service/spontaneous/wake.py)、[入口判定](../../../src/otomekairo/service/input/wake_pipeline.py)、[分離判断](../../../src/otomekairo/service/input/decision_comparison.py)。
契約: [自律判断のループ](../runtime/自律initiative_loop.md)、[保留意図候補の LLM 選別](保留意図候補のLLM選別.md)。

## 図 4: 自律作業 — 開始・各 step・終了

図 1・3 の `decision` が自律作業の開始（`kind=autonomous_run`）を決定すると、図 4 へ進む。
**コードで形式・参照 ID・対象作業の状態を検証して作業を保存し、初回 step を生成する。**
各 step が次の行動と完了・継続を決定し、行動と状態遷移を反映する。
終了時は、約束の更新と、終了サイクルの記憶統合を続けて行う。

```mermaid
sequenceDiagram
    participant C as OtomeKairo の処理
    participant L as 生成 API
    participant E as Embedding API
    participant D as 記憶 DB

    Note over C,L: 図 1・3 の decision で自律作業の開始を決定済み
    Note over C,D: コードで形式・参照 ID・対象作業の状態を検証
    opt 既存作業を置換する
        Note over C,D: 対象作業ごとに終了状態を保存<br>同図末尾の終了時処理を実行
    end
    C->>D: 新規作業を保存（autonomous_runs）
    D-->>C: 保存完了
    loop 初回・時刻到来・能力結果の反映後など、次の一手を判断する機会
        Note over C,D: 許可された観測viewを固定。新しい観測がある場合は共通の入力解釈・観測保存を実行
        Note over C,L: 同じ同期処理の解釈済みsnapshotは再利用。観測がないstepでは追加の観測解釈を行わない
        opt Skill の選別が必要
            C->>L: 使用する Skill を選別<br>（agent_skill_selection）
            L-->>C: 採用する Skill
            loop 未確認の関連 Skill・資料を追加で選ぶ間
                C->>L: 追加資料を選別<br>（agent_skill_material_selection）
                L-->>C: 追加で読む資料
            end
        end
        C->>L: 次の行動・状態遷移・発話本文を生成<br>（autonomous_step）
        L-->>C: action・transition・発話する場合の本文
        Note over C,D: 出力契約と作業の実行可能状態をコードで検証
        alt 能力実行を選んだ
            Note over C,D: 図 2 のプライバシーチェック・進行中の行動保存・配送を実行
        else 発話を選んだ
            Note over C,D: 発話を配送。開始元サイクルに本文を返す場合もある
            opt この step で発話イベントを記録する
                C->>D: 発話イベントを保存（events）
                D-->>C: 保存完了
            end
        else 外向き行動なし
            Note over C,D: 配送なし
        end
        Note over C,D: 先行する能力要求が終了する場合は ongoing_actions も更新する
        C->>D: 作業の状態遷移と履歴を保存（autonomous_runs）
        D-->>C: 保存完了
        Note over C,D: 継続・時刻待ち・結果待ち・終了<br>能力結果は図 2 で保存・履歴反映して次の step へ
    end

    opt 作業が終了状態へ遷移
        C->>D: 終了イベントを保存（events）
        D-->>C: 保存完了
        opt 更新対象の約束がある
            C->>L: 約束の履行状態に合わせた要約を生成<br>（commitment_lifecycle_summary）
            L-->>C: 更新する約束の要約
            C->>D: 約束の状態・要約・revision・リンクを保存
            D-->>C: 保存完了
            C->>D: 人物・対象の登録を更新（entity_registry など）
            D-->>C: 保存完了
            opt 更新本文の埋め込みが必要
                C->>E: 更新した約束を埋め込み
                E-->>C: ベクトル
            end
            C->>D: ベクトル索引を保存（vector_index_entries）
            D-->>C: 保存完了
            C->>D: 関係索引を再生成・保存（relation_index）
            D-->>C: 保存完了
        end
        C->>D: 約束の更新結果を作業へ保存（autonomous_runs）
        D-->>C: 保存完了
        C->>D: 終了サイクルの要約・検索履歴・追跡情報を保存
        D-->>C: 保存完了
        Note over C,D: 図 1 の同期記憶統合・追跡情報更新<br>・後処理ジョブ保存を実行
        C->>D: 終了時の統合結果を作業へ保存（autonomous_runs）
        D-->>C: 保存完了
    end
```

能力実行の結果待ちは step の後で行う。結果到着前に、要求を出した step の状態遷移が保存される。
送信見送り時の追加 step は図 2、生成自体の再送・修復は図 7 を参照する。

実装: [自律作業](../../../src/otomekairo/service/autonomous_run.py)、[約束の終了時更新](../../../src/otomekairo/memory/consolidator.py)。
契約: [自律作業](../runtime/autonomous_run.md)。

## 図 5: 記憶の後処理 — 索引同期と内省

入口は保存済みの `memory_postprocess_job`。当回の経験から生じた志向は、図 1・4 のターン記憶統合でエピソードと同時に保存する。
**同期の記憶保存後に開始できる処理であり、サイクル結果の返却とは完了順が固定されない。**
ジョブの開始、各データの更新、ジョブの終了は、それぞれ別に保存する。

```mermaid
sequenceDiagram
    participant C as OtomeKairo の処理
    participant L as 生成 API
    participant E as Embedding API
    participant D as 記憶 DB

    Note over C,D: 図 1・4 で保存したジョブを開始
    C->>D: ジョブの開始状態を保存（memory_postprocess_jobs）
    D-->>C: 保存完了
    opt 保存済みエピソード・記憶の索引更新がある
        opt 索引本文が変更され、埋め込み生成が必要
            C->>E: 保存済みエピソード・記憶を埋め込み
            E-->>C: ベクトル
        end
        C->>D: ベクトル索引を保存（vector_index_entries）
        D-->>C: 保存完了
    end
    opt ベクトル索引同期が成功し、内省の実行条件を満たす
        C->>D: 内省に使う記憶・エピソード・感情を参照
        D-->>C: 内省の根拠
        C->>D: 対象指向の感情状態を保存（affect_state）
        D-->>C: 保存完了
        opt 自己の好み・傾向の内省条件を満たす
            C->>L: 自己の好み・性格傾向の更新候補を生成<br>（memory_reflection_self_profile）
            L-->>C: 更新候補または空配列
            opt 検証通過した更新候補がある
                C->>L: 更新候補の根拠・人格枠内整合・継続性を独立照合<br>（memory_reflection_self_profile_review）
                L-->>C: 採否判定
            end
        end
        loop 要約を生成する対象範囲のバッチごと（最大6 scope）
            C->>L: 内省による集約要約を生成<br>（memory_reflection_summary）
            L-->>C: バッチ内の各 scope の集約要約または null
            opt 照合対象の本文がある
                C->>L: 集約要約の根拠・帰属・保存価値を照合（memory_reflection_summary_review）
                L-->>C: 保存判定
            end
        end
        loop 生成済み要約ごと、記憶への反映に意味比較が必要な場合
            C->>E: 要約候補と未キャッシュの比較対象を埋め込み
            E-->>C: 比較用ベクトル
        end
        C->>D: 要約・記憶更新・revision・記憶間リンクを保存
        D-->>C: 保存完了
        opt 要約などの索引更新がある
            opt 更新本文の埋め込みが必要
                C->>E: 更新した記憶を埋め込み
                E-->>C: ベクトル
            end
            C->>D: ベクトル索引を保存（vector_index_entries）
            D-->>C: 保存完了
        end
        C->>D: 内省の実行結果を保存（reflection_runs）
        D-->>C: 保存完了
    end
    C->>D: 保存済み正本から関係索引を再生成・保存（relation_index）
    D-->>C: 保存完了
    C->>D: 後処理結果をサイクル追跡情報へ保存（cycle_traces）
    D-->>C: 保存完了
    C->>D: ジョブの完了結果を保存（memory_postprocess_jobs）
    D-->>C: 保存完了
```

意味比較用の埋め込みは記憶更新を組み立てるために使い、索引用の埋め込みは保存した本文を検索へ反映するために使う。
内省の対象がなければ要約 API は呼ばない。関係索引は先行する補助処理の成否にかかわらず保存済み正本から再生成する。
scope ごとの生成失敗と、ジョブ全体の失敗の扱いは各契約を正とする。

実装: [記憶後処理](../../../src/otomekairo/service/memory.py)、[ジョブ実行](../../../src/otomekairo/memory/consolidator.py)、[ベクトル索引](../../../src/otomekairo/memory/vector.py)、[内省統合](../../../src/otomekairo/memory/reflection/consolidator.py)。
契約: [記憶更新と再整理](../memory/記憶更新と再整理.md)、[内省要約の LLM 生成](../memory/内省要約のLLM生成.md)、[自己の好みと傾向の内省育成](../memory/自己の好みと傾向の内省育成.md)、[感情モデル](../runtime/感情モデル.md)。

## 図 6: 視覚記憶 — 日次整理と長期記憶への昇格

入口は対象日の保存済み視覚記録。会話中の画像解釈とは別の処理機会に実行する。
**日次要約を保存してから支持根拠を審査し、採用できる記憶の保存後に検索索引を更新する。**

```mermaid
sequenceDiagram
    participant C as OtomeKairo の処理
    participant L as 生成 API
    participant E as Embedding API
    participant D as 記憶 DB

    C->>D: 対象日の保存済み視覚観測を参照（visual_observation_records）
    D-->>C: 視覚観測
    C->>L: 視覚観測を日単位で整理<br>（visual_daily_grouping）
    L-->>C: 観測グループと記憶候補
    C->>D: 日次要約と各観測の整理結果を保存<br>（daily_visual_digests・visual_observation_records）
    D-->>C: 保存完了
    opt 昇格候補と過去日の比較材料がある
        C->>D: 比較範囲のtopic・昇格先IDから現在の正本を取得
        D-->>C: 正本snapshotと観測source
        C->>L: 共通主張・反復支持・正本との関係を一括審査<br>（visual_daily_support、1回）
        L-->>C: 集約した主張・支持根拠・対象正本と意味関係
    end
    alt 保存する更新操作がある
        C->>D: 審査snapshotを照合し、推定記憶・根拠・revision・明示した意味関係を同時保存
        D-->>C: 保存完了
        opt 昇格記憶の索引更新がある
            opt 更新本文の埋め込みが必要
                C->>E: 昇格した記憶を埋め込み
                E-->>C: ベクトル
            end
            C->>D: ベクトル索引を保存（vector_index_entries）
            D-->>C: 保存完了
        end
        C->>D: 関係索引を再生成・保存（relation_index）
        D-->>C: 保存完了
        C->>D: 昇格結果を日次要約へ保存（daily_visual_digests）
        D-->>C: 保存完了
    else 候補・支持・更新操作がない
        C->>D: 昇格見送りを日次要約へ保存（daily_visual_digests）
        D-->>C: 保存完了
    end
```

日次整理が失敗した場合は失敗した日次要約を保存する。支持審査以降の失敗は昇格結果として保存し、先に保存した日次要約と区別する。

実装: [日次視覚整理](../../../src/otomekairo/service/visual_daily.py)、[記憶更新操作](../../../src/otomekairo/memory/actions.py)。
契約: [記憶更新と再整理の視覚記憶昇格](../memory/記憶更新と再整理.md#daily_visual_digest-からの長期記憶昇格)。

## 図 7: 共通 — 追加の再送・出力修復と処理の失敗確定

図 1〜6 の生成 API・プライバシーチェック API の矢印は、通常成功時の 1 回を示す。
**同じ位置で API 呼び出しが追加される場合**を下図に示す。
生成途中の provider エラーによる同一要求の再送と、受信した JSON の契約違反による修復は別の処理である。
一時的な API エラーや修復の試行は運用ログへ記録する。呼び出し元のサイクル・記憶統合などの失敗が確定した時点で、その処理結果を DB に保存する。

```mermaid
sequenceDiagram
    participant C as OtomeKairo の処理
    participant L as 対象の生成 API
    participant D as 記憶 DB

    Note over C,D: 呼び出し元の API 矢印の位置から開始<br>すでに完了した DB 保存は残る
    loop 初回生成と、JSON 契約違反時の修復生成（最大2段階）
        C->>L: 初回要求、または修復理由付きの要求
        L-->>C: 生成応答、または失敗
        opt provider の生成途中エラーで1回だけ再送する
            Note over C,L: 一時エラーと再送理由は運用ログへ記録
            C->>L: 同一モデル・同一入力・同一設定で再送
            L-->>C: 再送の生成応答、または失敗
        end
        alt transport が失敗（再送後も生成途中エラーの場合を含む）
            Note over C,D: 生成ループを終了し、呼び出し元の失敗境界へ
        else 本文を受信できた
            Note over C,L: 本文を JSON として解釈・検証
            alt 契約を満たす
                Note over C,D: 生成ループを終了<br>呼び出し元の次の処理・保存へ進む
            else 初回の JSON 解釈・契約検証が失敗
                Note over C,L: 修復理由を付け、同じ schema で次の生成へ
            else 修復後も契約違反
                Note over C,D: 生成ループを終了し、呼び出し元の失敗境界へ
            end
        end
    end

    opt 最終的に呼び出し元の処理が失敗した
        alt 入力解釈・想起選別・行動判断などサイクル中核の失敗
            C->>D: 入力イベントとサイクルの失敗結果を保存<br>（監査イベント・検索履歴・要約・追跡情報も含む）
            D-->>C: 保存完了
            Note over C,D: サイクルを internal_failure として確定・返却
        else 判断後の同期記憶統合が失敗
            C->>D: 記憶統合の失敗結果を監査イベントとして保存（events）
            D-->>C: 保存完了
            C->>D: 記憶統合の失敗を追跡情報へ保存（cycle_traces）
            D-->>C: 保存完了
            Note over C,D: 記憶統合を失敗として確定<br>保存済みの判断結果を返す
        else 状態生成・自律作業・scope・ジョブ・日次整理などの失敗
            Note over C,D: 各契約の単位で失敗を記録し、監査・追跡・処理状態を保存
        end
    end
```

HTTP 要求や schema の拒否、出力上限、content filter などは、JSON 修復へ進める生成応答とは区別する。
同一要求の再送でも生成途中エラーが続けば、その時点で明示失敗となる。
現在の実装では、サイクルや記憶統合の失敗結果に `failure_reason` として例外の文言も保存する。運用ログと DB に残る処理結果の役割は [デバッグ可能性](../runtime/デバッグ可能性.md) を参照する。
失敗範囲と追加呼び出しの条件は [LLM 構造化出力 transport](LLM構造化出力transport.md)、[LLM 補助契約共通](LLM補助契約共通.md)、各 role の契約を正とする。

実装: [生成・検証・修復](../../../src/otomekairo/llm/client.py)、[API transport](../../../src/otomekairo/llm/transport.py)、[入力失敗の確定](../../../src/otomekairo/service/input/cycle.py)、[記憶統合失敗の確定](../../../src/otomekairo/service/memory.py)。
