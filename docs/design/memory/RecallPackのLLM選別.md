# `RecallPack` の LLM 選別

## 位置づけ

この文書は `RecallPack` 候補選別を定める。
LLM 補助処理の共通境界、source pack、出力、failure、inspection の共通ルールは [../llm/LLM補助契約共通.md](../llm/LLM補助契約共通.md) を正とする。

## 採用方針

OtomeKairo では、`RecallPack` 全体を LLM 任せにはしない。

- 候補 retrieval はコードで行う
- `scope` / `memory_type` / `status` / `commitment_state` による候補境界はコードで守る
- vector 検索、検索上限、pre-limit、dedupe、global limit はコードで守る
- section 名と section への所属規則はコードで固定する
- `conflicts` の検出自体はコードで行う
- **どの候補を採るか、どの section を前に置くか、`conflicts` をどう短く説明するか** だけを LLM へ任せる

要するに、`何が候補になりうるか` はコードが決め、`今どれがより効くか` だけを LLM に任せる。

## 目的

- `RecallPack` の採用順を fixed weight ではなく意味的な優先度で決める
- `primary_recall_focus` / `secondary_recall_focuses` / `time_reference` を、硬い if 分岐ではなく文脈判断として効かせる
- `association` 候補を補助レーンのまま保ちつつ、採否そのものは意味的に決められるようにする
- `conflicts.summary_text` を固定文ではなく、競合の中身が分かる短い説明にする
- deterministic な境界、inspection、監査構造は壊さない

## 対象範囲

この設計の対象は次だけである。

- `RecallPack` 候補群の最終採用
- section ごとの優先配置
- `conflicts.summary_text`
- 候補 `memory_units` に付く `memory_link_summary`
- 選定後の `memory_link_context` trace
- source pack 構築
- LLM 入出力契約
- 失敗時の扱いと観測

## 対象外

この設計では次は変えない。

- 構造レーンと連想レーンの存在
- embedding query の生成そのもの
- vector 検索の実行
- `active_commitments` や `episodic_evidence` の候補条件
- section 名の集合
- `event_evidence` の生成
- `memory_links` をたどった候補外 `memory_unit` の追加
- 行動と本文を生成する `decision_generation`
- `MemoryActionResolver` や記憶更新の状態遷移

## 基本構成

`RecallPack` の LLM 選別は、次の 4 段に分ける。

1. コードが構造レーンと連想レーンで候補群を集める
2. コードが request-local な candidate ref を持つ source pack を作る
3. `recall_pack_selection` role が section 配置と採用候補を返す
4. コードが ref を実レコードへ戻し、dedupe / section limit / global limit を強制して `RecallPack` を確定する

ここで重要なのは、LLM が **候補の外側を増やさない** ことである。
新しい候補、未知 section、未検出 conflict を作ってはいけない。

## 論理 role

この処理の論理 role は `recall_pack_selection` とし、選択中の `model_preset` を使う。

この role の責務は次だけである。

- 候補群の中から、どの候補をどの順で `RecallPack` に採るべきかを返す
- `conflicts` 候補に対して短い `summary_text` を返す

この role を `input_interpretation` や `decision_generation` から分ける理由は次である。

- 想起の中心選別と、会話判断の責務を分離できる
- recall 品質の改善が decision prompt に波及しにくい
- 回帰時に「候補収集」と「候補選別」を分けて追える

## source pack の設計

LLM に渡すのは raw DB row 群ではなく、候補群を request-local ref へ変換した source pack とする。

最低限、次を含める。

```json
{
  "time_context": {
    "current_time_text": "現在時刻: 2026年4月25日 土曜日 9時00分00秒 / 生活タイムゾーン: 日本時間",
    "weekday": "saturday",
    "part_of_day": "morning"
  },
  "augmented_query_text": "この前の続きだけど、どう進める？",
  "current_person_ref": "person:external-123",
  "recall_hint": {
    "primary_recall_focus": "commitment",
    "secondary_recall_focuses": ["episodic"],
    "time_reference": "past",
    "focus_scopes": ["relationship:self|person:external-123"],
    "mentioned_entities": [],
    "mentioned_topics": [],
    "risk_flags": ["mixed_intent"]
  },
  "constraints": {
    "global_recall_limit": 40,
    "section_limits": {
      "self_model": 4,
      "person_model": 8,
      "relationship_model": 8,
      "active_topics": 4,
      "active_commitments": 8,
      "episodic_evidence": 6,
      "conflicts": 4
    }
  },
  "candidate_sections": [
    {
      "section_name": "active_commitments",
      "candidates": [
        {
          "candidate_ref": "candidate:active_commitments:1",
          "source_kind": "memory_unit",
          "retrieval_lane": "structured",
          "summary_text": "また体調の話の続きをする流れが残っている。",
          "memory_type": "commitment",
          "scope_type": "relationship",
          "scope_key": "self|person:external-123",
          "commitment_state": "open",
          "salience": 0.88,
          "memory_link_summary": {
            "label_counts": {
              "supports": 1,
              "about_same_scope": 1
            },
            "representative_links": [
              {
                "label": "supports",
                "direction": "incoming",
                "summary_text": "supports/incoming: 体調の話を続ける約束が確認済みである。"
              }
            ]
          }
        }
      ]
    },
    {
      "section_name": "episodic_evidence",
      "candidates": [
        {
          "candidate_ref": "candidate:episodic_evidence:1",
          "source_kind": "episode",
          "retrieval_lane": "association",
          "summary_text": "前回の相談の続きとして様子を確認した。",
          "primary_scope_type": "relationship",
          "primary_scope_key": "self|person:external-123",
          "open_loops": ["体調の変化をまた確認する"],
          "salience": 0.82
        }
      ]
    }
  ],
  "conflicts": [
    {
      "conflict_ref": "conflict:1",
      "compare_key": {
        "memory_type": "commitment",
        "scope_type": "relationship",
        "scope_key": "self|person:external-123",
        "subject_ref": "self",
        "predicate": "talk_again"
      },
      "variant_summaries": [
        "また体調の話の続きをする流れが残っている。",
        "いったん休んでから改めて話すつもりになっている。"
      ]
    }
  ]
}
```

`augmented_query_text` は検索・想起用の内部拡張クエリであり、ユーザー発話の原文ではない。
会話判断・発話の `input_text` と同一視しない。
`current_person_ref` は候補収集と同じ入力話者の参照を選別へ渡す。一人称で本人の好みや経験を尋ねる問いは、その人物の候補へ対応させる。同じ表示名の別人を参照で区別し、別人や第三者を尋ねる問いは問いと `recall_hint` の対象へ対応させる。話者のない入力では `null` とし、候補の表示名や最近の記憶から話者を補わない。

入力の原則は次である。

- `time_context` を渡し、各記憶・episode 候補には現在時刻基準の相対経過ラベル（`age_label`）を添える。表現の正本は [../runtime/時刻モデル.md](../runtime/時刻モデル.md) とする
- `candidate_ref` と `conflict_ref` は request-local な参照であり、永続 ID をそのまま渡さない
- 候補は section ごとに分けて渡す
- section 名は canonical なものだけを使う
- memory candidate は判断用と同じ主張投影を使い、要約、`subject_ref / predicate / object_ref_or_value`、状態・時点・有効期間と出所の qualifiers を保持する。主張の内容を要約だけへ縮めず、永続記憶 ID と根拠 event ID は渡さない
- `retrieval_lane` は残し、`association` 候補が補助レーンであることは downstream にも保つ
- `association_score` や query 種別は、source pack に残すが、本命判断値としては育てない
- `memory_link_summary` は label count と代表関係だけを持ち、永続 ID を含めない
- `memory_link_summary` は `supports / contradicts / derived_from / about_same_scope / affects` の関係を選別補助として渡す
- 有効状態、時点、関連先の扱いは [想起と判断.md](想起と判断.md#現在の理解と過去の報告) の圧縮表現の規則に従う
- `conflicts` には compare key と variant の短い summary だけを入れ、memory unit の内部 ID は渡さない

エピソードの構造レーンは最終採用上限の4倍まで取得し、検索上限内で得た連想レーンと重複を除いて選別へ渡す。最終採用上限まで候補を先に削らない。最終的な `episodic_evidence` の採用上限は6件のままとする。経緯や変化の順序を尋ねる問いでは、最初の報告、訂正、中間の変化、最後の状態の根拠を組として選ぶ。後の報告に含まれる過去の値と、その変化を報告した出来事の時点を区別する。

候補の採否は LLM が、現在の問いの照合に必要な主張の対象・内容・有効条件と、それを支える出来事を組にして判断する。曖昧さがある場合も、それを解消する根拠を残して無関係な候補を絞る。

## LLM 出力契約

LLM の出力は JSON object 1 個に固定する。

```json
{
  "section_selection": [
    {
      "section_name": "active_commitments",
      "candidate_refs": ["candidate:active_commitments:1"]
    },
    {
      "section_name": "episodic_evidence",
      "candidate_refs": ["candidate:episodic_evidence:1"]
    }
  ],
  "conflict_summaries": [
    {
      "conflict_ref": "conflict:1",
      "summary_text": "続けて話す流れと、いったん区切る流れの理解が並んでいる。"
    }
  ]
}
```

契約は次とする。

- 必須キーは `section_selection` と `conflict_summaries` の 2 つ
- `section_selection` は配列
- 各要素は `section_name` と `candidate_refs` を持つ
- `section_name` は `self_model / person_model / relationship_model / active_topics / active_commitments / episodic_evidence` のいずれかで、重複しない
- `candidate_refs` は source pack 内に存在する ref だけを使う
- 採らない section は `section_selection` に載せない
- `candidate_refs` は空配列にしない
- `candidate_refs` は section をまたいで重複しない
- candidate は元の所属 section から移動させない
- `conflict_summaries` の `conflict_ref` も source pack 内に存在する ref だけを使う
- `conflict_summaries` は source pack の `conflicts` にある各 `conflict_ref` を 1 回ずつ含む。`conflicts` が空なら `conflict_summaries` は空配列にする
- candidate 本文に訂正前後の値が併記されていても、`conflicts` にない競合を作らず、`candidate_ref` を `conflict_ref` として使わない
- `summary_text` は簡潔にし、改行なし、内部識別子なし、固定文の繰り返しではない

最終的な `RecallPack` では、コード側が ref を実 candidate へ戻し、同じ shape に射影する。

## プロンプト方針

system prompt では、少なくとも次を明示する。

- 内部処理 role `recall_pack_selection` として候補選別だけを行う
- 候補外のものを足さない
- section 名を発明しない
- `primary_recall_focus` を主軸にし、`secondary_recall_focuses` は軽い補助に留める
- `risk_flags` があるときは、広く拾うより断定を抑える
- `association` 候補は使えても、構造候補より無条件に優先しない
- `source_pack.time_context` と各候補の時期（`formed_at` / `age_label`）を現在時刻と照合し、問いが指す時期に合う記憶候補を選ぶ
- `primary_recall_focus=commitment` では open loop や active commitment を重く見やすくする
- `primary_recall_focus=episodic` や `time_reference=past` では `episodic_evidence` を前へ置きやすくする
- `conflicts.summary_text` では、何が競合しているかを短く説明する
- `conflicts` が空なら `conflict_summaries` を空配列にする
- 比較不能なら候補を広く並べるより、少なく選ぶ

user prompt では、入力文、`RecallHint`、constraint、候補 sections、conflicts をそのまま構造化で渡す。
`conflict_ref` の検証失敗時は、今回の `conflicts` にある有効な参照を validator error に示す。空の場合は `conflict_summaries=[]` を明示し、同じ source pack での repair に渡す。

## 処理フロー

実装時の flow は次とする。

1. 既存ロジックで構造候補と連想候補を集める
2. 既存ロジックで `conflicts` 候補を検出する
3. 候補 `memory_units` の周辺 `memory_links` を読み、candidate へ `memory_link_summary` を付ける
4. source pack 用に candidate ref / conflict ref を振る
5. `recall_pack_selection` role を呼ぶ
6. parse / contract が崩れたときだけ repair prompt で 1 回だけ再試行する
7. `section_selection` を実 candidate へ戻す
8. コード側で dedupe / section limit / global limit を強制する
9. `conflict_summaries` を対応する conflict 候補へ反映する
10. `selected_memory_ids` / `selected_episode_ids` / `selected_event_ids` を既存どおり計算する
11. 選定済み `memory_units` の周辺 `memory_links` を `memory_link_context` として読み直す
12. trace と retrieval run へ結果を記録する

## 失敗時の扱い

この設計では fallback 選別を入れない。
LLM が失敗したときに、古い fixed section priority や fixed score へ戻すことはしない。

この設計の失敗は、`event_evidence` と違って optional ではない。
`RecallPack` の中心選別そのものを置き換えるため、失敗時は recall step を失敗として扱う。

- `recall_pack_selection` が repair 1 回後も parse / contract を満たせなければ、その cycle は `internal_failure` にする
- `retrieval_runs.result_status=failed` とし、failure reason を残す
- `events` には `recall_pack_selection_failure` を残す
- 失敗後に old selection ロジックや空の `RecallPack` で続行しない

一方で、**contract は通るが deterministic 制約で一部 ref が落ちる** ケースは failure ではない。
この場合は trace に dropped ref を残して継続する。

## 観測と監査

inspection で追いやすくするため、`cycle_trace.recall_trace` に `recall_pack_selection` を追加する。

最低限、次を持つ。

- `candidate_section_counts`
- `selected_section_order`
- `selected_candidate_refs`
- `dropped_candidate_refs`
- `conflict_summary_count`
- `memory_link_count`
- `memory_link_label_counts`
- `memory_link_representative_links`
- `result_status`
- `failure_reason`

`retrieval_runs.payload_json` には、少なくとも次を追加する。

- `recall_pack_selection.result_status`
- `recall_pack_selection.selected_section_order`
- `recall_pack_selection.selected_candidate_count`
- `recall_pack_selection.dropped_candidate_count`
- `recall_pack_selection.memory_link_count`
- `recall_pack_selection.memory_link_label_counts`
- `memory_link_context.link_count`
- `memory_link_context.label_counts`

監査 event として `recall_pack_selection_failure` を追加する。
この event は `RecallHint` failure と同様に、cycle 単位の失敗理由を追えるようにする。

## 想起と判断との関係

[想起と判断.md](想起と判断.md) は、`RecallPack` の意味境界と section 構成を定める上位設計である。

この文書は、その候補選別と section 配置を LLM で行うための実装設計として次を具体化する。

- role
- source pack
- structured output 契約
- failure の扱い
- inspection と監査への出し方

この機能で実装上やることは、要するに次である。

- fixed priority / fixed boost / fixed rerank を本命として育てない
- candidate retrieval と deterministic 制約はコード側へ残す
- 最終採用と `conflicts` 文面だけを専用 role へ分離する
- 失敗を fallback で隠さず、cycle failure として監査へ出す

## この設計で守ること

- `RecallPack` の section 名と意味境界は変えない
- LLM は候補の外側を増やさない
- `association` 候補は補助レーンのまま扱う
- deterministic な件数制約は最後に必ずコード側で強制する
- 失敗を fallback で隠さない
