"""Self-profile (own preferences & personality tendencies) reflective extraction and review contracts."""
from __future__ import annotations

import json
from typing import Any

from otomekairo.llm.contexts import PersonaContext
from otomekairo.llm.contracts import (
    LLMError,
    MAX_MEMORY_REFLECTION_SUMMARY_LENGTH,
    _validate_exact_keys,
    validate_memory_reflection_summary_text,
)
from otomekairo.memory.reflection.constants import (
    REFLECTION_SELF_PROFILE_MAX_PREFERENCE_UPDATES,
    REFLECTION_SELF_PROFILE_MAX_TENDENCY_UPDATES,
    REFLECTION_SELF_PROFILE_MAX_UPDATES,
    REFLECTION_SELF_PROFILE_MIN_PREFERENCE_CREATE_EPISODES,
    REFLECTION_SELF_PROFILE_MIN_TENDENCY_CREATE_EPISODES,
)
from otomekairo.memory.utils import normalized_memory_object_hint


SELF_PROFILE_MEMORY_TYPES = {"preference", "tendency"}
SELF_PROFILE_OPERATIONS = {"create", "reinforce", "refine", "supersede", "dormant"}
SELF_PROFILE_POLARITY_VALUES = {"positive", "negative", "neutral"}

SELF_PROFILE_UPDATE_KEYS = {
    "memory_type",
    "operation",
    "target_memory_ref",
    "predicate_hint",
    "object_hint",
    "polarity",
    "summary_text",
    "evidence_episode_refs",
    "evidence_event_refs",
    "persona_alignment_note",
    "reason_summary",
}
SELF_PROFILE_REVIEW_ITEM_KEYS = {
    "candidate_ref",
    "reason_summary",
    "evidence_supported",
    "within_persona_bounds",
    "beyond_persona_restatement",
    "durable_and_distinct",
}


def build_self_profile_reflection_messages(
    *,
    persona_context: PersonaContext,
    source_pack: dict[str, Any],
) -> list[dict[str, str]]:
    enriched_pack = {
        **source_pack,
        "persona_context": persona_context.to_prompt_payload(),
    }
    return [
        {
            "role": "system",
            "content": (
                "内部処理 role `memory_reflection_self_profile` として、蓄積された経験と感情反応から"
                "自己の好み（preference）と経験由来の性格傾向（tendency）の更新候補を整理します。\n"
                "入力の persona_context は変わらない人格の基底です。ここで行うのは人格設定の書き換えではなく、"
                "persona_context の核となるキャラ性・価値観・原則の枠内で、これまでの具体的な経験から新たに育った好みと癖を見極めることです。\n"
                "変更すべき項目がない場合は {\"updates\": []} を返します。\n"
                "1回で返せる updates は最大5件（preference 最大3件、tendency 最大2件）です。\n"
                "\n"
                "## preference（自分の好み・苦手）\n"
                "- 話題、食べ物、活動、雰囲気、進め方など具体的な対象に対する自己の持続的な好み・苦手・惹かれ方を扱います。\n"
                "- 新規作成（create）は、異なる2件以上のエピソード（evidence_episode_refs >= 2）と一次資料（evidence_event_refs >= 1）で支持される場合に限ります。\n"
                "- 明言していなくても、複数エピソードや episode_affects / affect_states で同じ対象への好意・心地よさ・苦手反応が反復している場合は好みとして抽出できます。\n"
                "- create / refine / supersede では predicate_hint（短い意味軸）、object_hint（{kind, value} または null）、polarity（positive / negative / neutral）、summary_text を返します。\n"
                "\n"
                "## tendency（経験から育つ性格傾向・癖）\n"
                "- 対象をまたぐ対話の間合い、好奇心の向き、判断や独り言の癖など、経験の反復から滲み出た自己の傾向を扱います。\n"
                "- 新規作成（create）は、異なる3件以上のエピソード（evidence_episode_refs >= 3）と一次資料（evidence_event_refs >= 1）で支持される場合に限ります。\n"
                "- active な tendency の上限は tendency_capacity.max_active（5件）です。枠が埋まっている状態で新しい傾向を作る場合は、既存項目への supersede または dormant を組み合わせて整理します。\n"
                "- tendency では object_hint=null、polarity=null とし、predicate_hint に短い意味軸、summary_text に傾向の内容を記述します。\n"
                "\n"
                "## 操作の使い分け\n"
                "- create: 新しい好み・傾向を立ち上げる（target_memory_ref=null）。既存の項目と同じ方向性なら create せず reinforce / refine を使う。\n"
                "- reinforce: existing_self_preferences / existing_self_tendencies の既存項目が、今回の新しいエピソード（episodes の is_new_since_last_reflection=true かつ対象項目の supporting_episode_ids に未登録の episode_id）で再確認・強化されたときだけ選ぶ"
                "（predicate_hint / object_hint / polarity / summary_text はすべて null、evidence_episode_refs に未登録の新規エピソードを1件以上、evidence_event_refs >= 1）。"
                "すでに status=confirmed かつ十分定着している項目（例: confidence >= 0.85）は内容に変化がない限り毎回の reinforce を省略し、主に status=inferred の再確認・昇格や明確な変化（refine / supersede / dormant）に絞る。"
                "既知の supporting_episode_ids しか根拠がない項目は reinforce せず変更なしとする。\n"
                "- refine: 既存項目の表現や条件を経験に合わせて具体化・微調整する（target_memory_ref 指定、evidence_episode_refs >= 1、evidence_event_refs >= 1）。\n"
                "- supersede: 既存の好み・傾向が経験を通じて別の方向へ変わったため置き換える（target_memory_ref 指定、evidence_episode_refs >= 1、evidence_event_refs >= 1）。好みが変化した場合は新項目を並存作成せず既存項目へ supersede を選ぶ。\n"
                "- dormant: 最近の経験と合わなくなった、または支持が薄れた既存項目を前面から下げる（target_memory_ref 指定、predicate_hint / object_hint / polarity / summary_text はすべて null）。\n"
                "\n"
                "## 共通ルール\n"
                "- source_events の role=assistant（自己自身の発話・選択・反応）を主語の基準として判断する。相手（role=person）が語った相手の好み（例: 相手の好きな食べ物や趣味）に対して相槌・共感・祝福を返しただけのやり取りは相手の好みであり、自己の好み・傾向には含めない。\n"
                "- persona_context の役割・核となる価値観・基本姿勢を言い換えただけの候補（「〜を大切にしている」「〜という価値観が定着している」等）は作らず、persona_context に書かれていない具体的な対象・場面・行動の癖として経験から新たに具体化されたものだけを選ぶ。\n"
                f"- summary_text は {MAX_MEMORY_REFLECTION_SUMMARY_LENGTH} 文字以内で簡潔に書き、改行や内部識別子を含めません。\n"
                "- create / refine / supersede では persona_alignment_note に、persona_context の枠内とどう整合し、経験から何が新たに育ったかを簡潔に示します。\n"
                "- target_memory_ref / evidence_episode_refs / evidence_event_refs は入力に提示された正本IDをそのまま使います。\n"
                "- 返すトップレベルキーは updates だけです。"
            ),
        },
        {
            "role": "user",
            "content": json.dumps(enriched_pack, ensure_ascii=False),
        },
    ]


def build_self_profile_reflection_repair_prompt(validation_error: str) -> str:
    return (
        "前回の出力は memory_reflection_self_profile 契約を満たしていませんでした。\n"
        f"validator_error: {validation_error}\n"
        "同じ入力の正本IDだけを使い、updates 配列だけを持つ JSON オブジェクト 1 個を返し直してください。\n"
        "各要素は memory_type, operation, target_memory_ref, predicate_hint, object_hint, polarity, "
        "summary_text, evidence_episode_refs, evidence_event_refs, persona_alignment_note, reason_summary の 11 キーを持ちます。\n"
        "create では target_memory_ref=null、preference は異なる2件以上・tendency は異なる3件以上の evidence_episode_refs と1件以上の evidence_event_refs が必要です。\n"
        "tendency および reinforce / dormant では object_hint を必ず null にし、reinforce / dormant では predicate_hint, polarity, summary_text も null にしてください。\n"
        "reinforce では対象の既存 supporting_episode_ids に含まれない新しいエピソードを1件以上含め、新しい根拠がない項目は除外して（候補がなければ {\"updates\": []}）返してください。"
    )


def build_self_profile_reflection_review_messages(
    *,
    persona_context: PersonaContext,
    source_pack: dict[str, Any],
) -> list[dict[str, str]]:
    enriched_pack = {
        **source_pack,
        "persona_context": persona_context.to_prompt_payload(),
    }
    return [
        {
            "role": "system",
            "content": (
                "内部処理 role `memory_reflection_self_profile_review` として、"
                "自己の好み（preference）と性格傾向（tendency）の更新候補を、一次根拠と人格設定に照らして独立に審査します。\n"
                "candidates の各 candidate_ref について、ちょうど 1 件ずつ判定を reviews 配列で返してください。\n"
                "各要素は candidate_ref, reason_summary, evidence_supported, within_persona_bounds, "
                "beyond_persona_restatement, durable_and_distinct の 6 キーを持ちます。\n"
                "\n"
                "判定基準:\n"
                "- evidence_supported: 参照された episodes / episode_affects / affect_states / source_events から主張と操作が実際に裏付けられる。\n"
                "  source_events の発話者（role=assistant か role=person か）を必ず確認し、相手が語った相手の好み（例: 相手の好きな食べ物や趣味）に対して自己が相槌・共感・祝福を返しただけの候補は自己の好みではないため false にする。\n"
                "  reinforce の場合は、対象項目の既存 supporting_episode_ids に含まれない新しいエピソードによって再確認されていることも確認する。\n"
                "  単発の出来事の過剰一般化や根拠にない推測も false にする。\n"
                "- within_persona_bounds: 候補が persona_context の核となるキャラ性・価値観・原則と矛盾せず、枠内での肉付け・癖に収まっている。\n"
                "  dormant の場合は既存項目を下げる操作なので true とします。\n"
                "- beyond_persona_restatement: create / refine / supersede の内容を persona_context の各文と直接照合し、"
                "persona_context に既に書かれている役割・価値観・対人姿勢を「〜が定着している」「〜を大切にしている」と言い換えただけの候補は false にする。"
                "persona_context には書かれていない具体的な対象・場面・行動の癖として経験から新たに具体化されている場合だけ true にする。"
                "reinforce / dormant は既存項目の維持・整理なので true とします。\n"
                "- durable_and_distinct: 一時的な気分やその場限りの相槌ではなく継続的に保持する価値があり、"
                "既存の active 項目や同時候補と重複していない。\n"
                "\n"
                "4判定がすべて true の候補だけが保存されます。少しでも根拠不足や人格逸脱があれば該当軸を false にして理由を reason_summary に書いてください。\n"
                "返すトップレベルキーは reviews だけです。"
            ),
        },
        {
            "role": "user",
            "content": json.dumps(enriched_pack, ensure_ascii=False),
        },
    ]


def build_self_profile_reflection_review_repair_prompt(validation_error: str) -> str:
    return (
        "前回の出力は memory_reflection_self_profile_review 契約を満たしていませんでした。\n"
        f"validator_error: {validation_error}\n"
        "入力の candidates にある各 candidate_ref に対してちょうど1件ずつ、"
        "candidate_ref, reason_summary, evidence_supported, within_persona_bounds, "
        "beyond_persona_restatement, durable_and_distinct を持つ reviews 配列の JSON を返してください。"
    )


def _validate_unique_id_list(values: Any, *, allowed: set[str], label: str) -> list[str]:
    if not isinstance(values, list) or any(not isinstance(item, str) or not item.strip() for item in values):
        raise LLMError(f"{label} は空でないID文字列の配列である必要があります。")
    if len(set(values)) != len(values):
        raise LLMError(f"{label} に重複したIDを含めてはいけません。")
    unknown = [item for item in values if item not in allowed]
    if unknown:
        raise LLMError(f"{label} に提示外のIDが含まれています: {unknown!r}")
    return values


def validate_self_profile_reflection_contract(
    payload: Any,
    *,
    source_pack: dict[str, Any],
) -> None:
    if not isinstance(payload, dict):
        raise LLMError("SelfProfileReflection は JSON object である必要があります。")
    _validate_exact_keys(payload, {"updates"}, "SelfProfileReflection")
    updates = payload["updates"]
    if not isinstance(updates, list):
        raise LLMError("SelfProfileReflection updates は配列である必要があります。")
    if len(updates) > REFLECTION_SELF_PROFILE_MAX_UPDATES:
        raise LLMError(
            f"SelfProfileReflection updates は最大 {REFLECTION_SELF_PROFILE_MAX_UPDATES} 件までです。"
        )

    existing_preferences = {
        str(item["memory_unit_id"]): item
        for item in source_pack.get("existing_self_preferences", [])
        if isinstance(item, dict) and isinstance(item.get("memory_unit_id"), str)
    }
    existing_tendencies = {
        str(item["memory_unit_id"]): item
        for item in source_pack.get("existing_self_tendencies", [])
        if isinstance(item, dict) and isinstance(item.get("memory_unit_id"), str)
    }
    allowed_episode_ids = {
        str(item["episode_id"])
        for item in source_pack.get("episodes", [])
        if isinstance(item, dict) and isinstance(item.get("episode_id"), str)
    }
    allowed_event_ids = {
        str(event_id)
        for event_id in (source_pack.get("source_events") or {}).keys()
        if isinstance(event_id, str) and event_id
    }

    seen_targets: set[str] = set()
    type_counts = {"preference": 0, "tendency": 0}

    for index, item in enumerate(updates):
        label = f"SelfProfileReflection updates[{index}]"
        if not isinstance(item, dict):
            raise LLMError(f"{label} は object である必要があります。")
        _validate_exact_keys(item, SELF_PROFILE_UPDATE_KEYS, label)

        memory_type = item["memory_type"]
        if memory_type not in SELF_PROFILE_MEMORY_TYPES:
            raise LLMError(f"{label}.memory_type は preference または tendency である必要があります。")
        type_counts[memory_type] += 1

        operation = item["operation"]
        if operation not in SELF_PROFILE_OPERATIONS:
            raise LLMError(f"{label}.operation が不正です。")

        target_ref = item["target_memory_ref"]
        if operation == "create":
            if target_ref is not None:
                raise LLMError(f"{label}.target_memory_ref は create では null である必要があります。")
        else:
            existing_map = existing_preferences if memory_type == "preference" else existing_tendencies
            if not isinstance(target_ref, str) or target_ref not in existing_map:
                raise LLMError(
                    f"{label}.target_memory_ref は提示された既存 {memory_type} の memory_unit_id である必要があります。"
                )
            if target_ref in seen_targets:
                raise LLMError(f"{label}.target_memory_ref が重複しています: {target_ref!r}")
            seen_targets.add(target_ref)

        if operation in {"create", "refine", "supersede"}:
            if not isinstance(item["predicate_hint"], str) or not item["predicate_hint"].strip():
                raise LLMError(f"{label}.predicate_hint は非空文字列である必要があります。")
            validate_memory_reflection_summary_text(item["summary_text"], label=label)
            if not isinstance(item["persona_alignment_note"], str) or not item["persona_alignment_note"].strip():
                raise LLMError(f"{label}.persona_alignment_note は非空文字列である必要があります。")
            if memory_type == "preference":
                try:
                    normalized_memory_object_hint(item["object_hint"])
                except ValueError as exc:
                    raise LLMError(f"{label}.object_hint: {exc}") from exc
                if item["polarity"] not in SELF_PROFILE_POLARITY_VALUES:
                    raise LLMError(f"{label}.polarity は positive / negative / neutral のいずれかである必要があります。")
            else:
                if item["object_hint"] is not None:
                    raise LLMError(f"{label}.object_hint は tendency では null である必要があります。")
                if item["polarity"] is not None:
                    raise LLMError(f"{label}.polarity は tendency では null である必要があります。")
        else:
            for null_field in ("predicate_hint", "object_hint", "polarity", "summary_text"):
                if item[null_field] is not None:
                    raise LLMError(f"{label}.{null_field} は {operation} では null である必要があります。")
            if item["persona_alignment_note"] is not None and not isinstance(item["persona_alignment_note"], str):
                raise LLMError(f"{label}.persona_alignment_note は文字列または null である必要があります。")

        episode_refs = _validate_unique_id_list(
            item["evidence_episode_refs"],
            allowed=allowed_episode_ids,
            label=f"{label}.evidence_episode_refs",
        )
        event_refs = _validate_unique_id_list(
            item["evidence_event_refs"],
            allowed=allowed_event_ids,
            label=f"{label}.evidence_event_refs",
        )
        if operation == "create":
            min_episodes = (
                REFLECTION_SELF_PROFILE_MIN_TENDENCY_CREATE_EPISODES
                if memory_type == "tendency"
                else REFLECTION_SELF_PROFILE_MIN_PREFERENCE_CREATE_EPISODES
            )
            if len(episode_refs) < min_episodes:
                raise LLMError(
                    f"{label}.evidence_episode_refs は {memory_type} の create で異なる {min_episodes} 件以上必要です。"
                )
            if not event_refs:
                raise LLMError(f"{label}.evidence_event_refs は create で1件以上必要です。")
        elif operation in {"reinforce", "refine", "supersede"}:
            if not episode_refs:
                raise LLMError(f"{label}.evidence_episode_refs は {operation} で1件以上必要です。")
            if not event_refs:
                raise LLMError(f"{label}.evidence_event_refs は {operation} で1件以上必要です。")
            if operation == "reinforce":
                existing_map = existing_preferences if memory_type == "preference" else existing_tendencies
                existing_item = existing_map[target_ref]
                known_episodes = {
                    ep_id
                    for ep_id in (existing_item.get("supporting_episode_ids") or [])
                    if isinstance(ep_id, str) and ep_id
                }
                if not any(ep_id not in known_episodes for ep_id in episode_refs):
                    new_episode_ids = [
                        ep_id
                        for ep_id in (source_pack.get("new_episode_ids") or [])
                        if isinstance(ep_id, str) and ep_id
                    ]
                    raise LLMError(
                        f"{label}.evidence_episode_refs（対象 {target_ref}）は既存の supporting_episode_ids に含まれない新しいエピソードを1件以上含む必要があります。"
                        f"指定={episode_refs!r}, 既知={sorted(known_episodes)!r}, 今回の新規候補={new_episode_ids!r}。"
                        "新しい根拠がない場合はこの reinforce を外し、他に更新がなければ {\"updates\": []} を返してください。"
                    )

        if not isinstance(item["reason_summary"], str) or not item["reason_summary"].strip():
            raise LLMError(f"{label}.reason_summary は非空文字列である必要があります。")

    if type_counts["preference"] > REFLECTION_SELF_PROFILE_MAX_PREFERENCE_UPDATES:
        raise LLMError(
            f"SelfProfileReflection preference 更新は最大 {REFLECTION_SELF_PROFILE_MAX_PREFERENCE_UPDATES} 件までです。"
        )
    if type_counts["tendency"] > REFLECTION_SELF_PROFILE_MAX_TENDENCY_UPDATES:
        raise LLMError(
            f"SelfProfileReflection tendency 更新は最大 {REFLECTION_SELF_PROFILE_MAX_TENDENCY_UPDATES} 件までです。"
        )


def validate_self_profile_reflection_review_contract(
    payload: Any,
    *,
    candidate_refs: list[str],
) -> None:
    if not isinstance(payload, dict):
        raise LLMError("SelfProfileReflectionReview は JSON object である必要があります。")
    _validate_exact_keys(payload, {"reviews"}, "SelfProfileReflectionReview")
    reviews = payload["reviews"]
    if not isinstance(reviews, list):
        raise LLMError("SelfProfileReflectionReview reviews は配列である必要があります。")
    expected = set(candidate_refs)
    seen: set[str] = set()
    for index, item in enumerate(reviews):
        label = f"SelfProfileReflectionReview reviews[{index}]"
        if not isinstance(item, dict):
            raise LLMError(f"{label} は object である必要があります。")
        _validate_exact_keys(item, SELF_PROFILE_REVIEW_ITEM_KEYS, label)
        ref = item["candidate_ref"]
        if not isinstance(ref, str) or ref not in expected:
            raise LLMError(f"{label}.candidate_ref が提示候補にありません: {ref!r}")
        if ref in seen:
            raise LLMError(f"{label}.candidate_ref が重複しています: {ref!r}")
        seen.add(ref)
        if not isinstance(item["reason_summary"], str) or not item["reason_summary"].strip():
            raise LLMError(f"{label}.reason_summary は非空文字列である必要があります。")
        for bool_field in (
            "evidence_supported",
            "within_persona_bounds",
            "beyond_persona_restatement",
            "durable_and_distinct",
        ):
            if not isinstance(item[bool_field], bool):
                raise LLMError(f"{label}.{bool_field} は真偽値である必要があります。")
    missing = [ref for ref in candidate_refs if ref not in seen]
    if missing:
        raise LLMError(f"SelfProfileReflectionReview に不足した candidate_ref があります: {missing!r}")
