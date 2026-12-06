from __future__ import annotations

from copy import deepcopy
from typing import Any


SUPPORT_KINDS = {
    "person_statement", "person_confirmation", "person_correction",
    "verified_result", "independent_events", "self_commitment", "self_preference", "inference", "unsupported",
}
CONFIRMED_SUPPORT_KINDS = SUPPORT_KINDS - {"self_preference", "inference", "unsupported"}
RETENTION_KINDS = {"long_term", "episode_only"}
PERSON_SUPPORT_KINDS = {"person_statement", "person_confirmation", "person_correction"}
SOURCE_BY_SUPPORT = {
    "person_statement": "explicit_statement", "person_confirmation": "explicit_confirmation",
    "person_correction": "explicit_correction", "verified_result": "verified_result",
    "independent_events": "independent_events", "self_commitment": "self_commitment",
    "self_preference": "self_preference", "inference": "inference", "unsupported": "inference",
}


def _is_external_primary_source(source: dict[str, Any]) -> bool:
    return (
        source.get("role") in {"person", "observation", "capability"}
        or source.get("kind") in {"capability_result", "autonomous_run_terminal"}
        or "observation_result" in source.get("usage_roles", [])
    )


def memory_evidence_sources(
    *, input_text: str, speech_text: str | None, decision: dict[str, Any],
    memory_context: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """一次資料を正本IDごとに一件へまとめ、当回の用途と発話者を保持する。"""
    context = memory_context or {}
    by_ref: dict[str, dict[str, Any]] = {}

    def add(ref: str, usage: str, **fields: Any) -> dict[str, Any]:
        if not isinstance(ref, str) or not ref:
            raise ValueError(f"Memory evidence requires a canonical ID: {usage}")
        source = by_ref.setdefault(ref, {"ref": ref, "usage_roles": []})
        source.update(fields)
        if usage not in source["usage_roles"]:
            source["usage_roles"].append(usage)
        return source

    events = context.get("events", [])
    current_event_ids = {
        event["event_id"]
        for event in events
        if isinstance(event, dict) and isinstance(event.get("event_id"), str) and event["event_id"]
    }
    for event in events:
        add(event["event_id"], "event", **{key: event[key] for key in (
            "event_id", "cycle_id", "kind", "role", "speaker_ref", "created_at", "text_summary",
            "terminal_status", "run_id",
        ) if key in event})
    input_events = [event for event in events
                    if event.get("kind") == context.get("input_event_kind", "conversation_input")]
    if len(input_events) != 1:
        raise ValueError("Memory evidence requires exactly one current input event.")
    current = context.get("current_input") or {}
    source = add(input_events[0]["event_id"], "input", text=input_text)
    if "role" not in source:
        source["role"] = context.get("input_event_role") or current.get("sender_kind") or "unknown"
    if "speaker_ref" not in source and current.get("sender_ref"):
        source["speaker_ref"] = current["sender_ref"]
    if source["role"] == "unknown" and str(source.get("speaker_ref", "")).startswith("person:"):
        source["role"] = "person"
    if context.get("observation_summary"):
        add(source["ref"], "observation_result", observation_summary=context["observation_summary"])
    for event in events:
        if event.get("kind") == "speech" and speech_text:
            add(event["event_id"], "speech", text=speech_text)
        elif event.get("kind") == "decision":
            add(event["event_id"], "decision", payload=decision)
    for turn in context.get("person_utterances", []):
        ref = turn["event_id"]
        fields = {key: turn[key] for key in ("event_id", "cycle_id", "speaker_ref", "text", "created_at") if key in turn}
        if ref not in by_ref:
            fields.update(kind="person_utterance", role="person")
        add(ref, "utterance", **fields)
    for observation in context.get("current_visual_observations") or []:
        ref = observation["visual_observation_id"] if "visual_observation_id" in observation else observation["observation_id"]
        add(ref, "observation", kind="observation", role="observation", payload=observation,
            **{key: observation[key] for key in (
                "visual_observation_id", "observation_id", "vision_source_id", "request_id", "observed_at",
            ) if key in observation})
    if context.get("autonomous_run_summary"):
        run = context["autonomous_run_summary"]
        add(run["run_id"], "autonomous_run", kind="execution", role="system", payload=run,
            **{key: run[key] for key in ("run_id", "status") if key in run})
    available_cycles = {
        source["cycle_id"] for source in by_ref.values()
        if source.get("cycle_id") and source.get("kind") not in {"decision", "event_evidence_precise_check"}
    }
    has_external_primary = any(_is_external_primary_source(source) for source in by_ref.values())
    for source in by_ref.values():
        allowed = {"inference", "unsupported"}
        if source.get("role") == "person":
            allowed.update(PERSON_SUPPORT_KINDS)
        if source.get("kind") == "speech" or "autonomous_run" in source["usage_roles"]:
            allowed.add("self_commitment")
        if source.get("kind") == "speech" and has_external_primary:
            allowed.add("self_preference")
        if source.get("kind") in {"observation", "execution", "capability_result", "autonomous_run_terminal"} or "observation_result" in source["usage_roles"]:
            allowed.add("verified_result")
        if len(available_cycles) >= 2 and source.get("cycle_id") and source.get("kind") not in {"decision", "event_evidence_precise_check"}:
            allowed.add("independent_events")
        source["support_kinds"] = sorted(allowed)
        source["state_update_kinds"] = _state_update_kinds_for_source(source, current_event_ids=current_event_ids)
    return list(by_ref.values())


def _state_update_kinds_for_source(source: dict[str, Any], *, current_event_ids: set[str]) -> list[str]:
    usage = source.get("usage_roles", [])
    is_current = (
        source.get("event_id") in current_event_ids
        or "observation" in usage
        or "autonomous_run" in usage
    )
    if not is_current:
        return []
    if (
        source.get("role") in {"person", "observation", "capability"}
        or source.get("kind") in {"capability_result", "autonomous_run_terminal"}
        or "observation_result" in usage
    ):
        return ["commitment_update", "interest_create", "interest_end", "interest_update"]
    if source.get("kind") == "speech" or "autonomous_run" in usage:
        return ["commitment_update", "interest_end"]
    return []


def validate_memory_grounding(candidate: dict[str, Any], sources: list[dict[str, Any]] | None = None) -> None:
    grounding = candidate["grounding"]
    if not isinstance(grounding, dict) or set(grounding) != {
        "evidence_refs", "support_kind", "retention", "retention_reason",
    }:
        raise ValueError("grounding は evidence_refs/support_kind/retention/retention_reason を持つ object です。")
    refs = grounding["evidence_refs"]
    if (not isinstance(refs, list) or not refs or any(not isinstance(ref, str) or not ref for ref in refs)
            or len(set(refs)) != len(refs)):
        raise ValueError("grounding.evidence_refs は重複のない非空の参照配列です。")
    kind = grounding["support_kind"]
    if not isinstance(kind, str) or kind not in SUPPORT_KINDS:
        raise ValueError("grounding.support_kind が不正です。")
    if not isinstance(grounding["retention"], str) or grounding["retention"] not in RETENTION_KINDS:
        raise ValueError("grounding.retention が不正です。")
    if not isinstance(grounding["retention_reason"], str) or not grounding["retention_reason"].strip():
        raise ValueError("grounding.retention_reason は非空文字列です。")
    if kind == "unsupported" and grounding["retention"] != "episode_only":
        raise ValueError("unsupported の候補は episode_only に置きます。")
    if "source" in candidate["qualifiers_hint"]:
        raise ValueError("根拠分類は grounding.support_kind に置きます。qualifiers_hint.source は使いません。")
    if candidate["scope"] == "self" and kind in PERSON_SUPPORT_KINDS:
        raise ValueError(
            "person_* は本人発話による人物・関係・話題・世界の根拠であり、scope=self には使いません。"
            "自己の好みは support_kind=self_preference、自己の約束は support_kind=self_commitment、"
            "他者の好みや事実は scope=entity / relationship に記録してください。"
        )
    if (
        candidate["scope"] == "self"
        and candidate["memory_type"] == "preference"
        and grounding["retention"] == "long_term"
        and kind != "self_preference"
    ):
        raise ValueError(
            "scope=self の長期 preference 候補は support_kind=self_preference を使い、"
            "当回の自己の speech と外界の一次資料の双方を参照してください。"
        )
    if kind == "self_preference":
        if (
            candidate["scope"] != "self"
            or str(candidate["subject_hint"]).strip() != "self"
            or candidate["memory_type"] != "preference"
        ):
            raise ValueError(
                "self_preference は scope=self, subject_hint=self, memory_type=preference の自己の好み候補に限定されます。"
            )
        if candidate["qualifiers_hint"].get("polarity") not in {"positive", "negative", "neutral"}:
            raise ValueError(
                "self_preference では qualifiers_hint.polarity に positive / negative / neutral のいずれかを指定してください。"
            )
    if sources is None:
        return
    by_ref = {source["ref"]: source for source in sources}
    unknown = [ref for ref in refs if ref not in by_ref]
    if unknown:
        raise ValueError(
            f"grounding.evidence_refs は提示された正本IDを使います。unknown_refs={unknown!r}; allowed_refs={list(by_ref)!r}"
        )
    selected = [by_ref[ref] for ref in refs]
    if (kind not in {"self_commitment", "independent_events"}
            and grounding["retention"] == "long_term" and not any(
                _is_external_primary_source(source)
                for source in selected
            )):
        selected_roles = [(source["ref"], source.get("kind"), source.get("role")) for source in selected]
        raise ValueError(
            "長期理解は本人発話・観測・実行結果などの一次経験に結び付けます。"
            "単回のシステム通知や自己の発話・判断だけの候補は episode_only に置き、その出来事をepisodeに記録します。"
            f"selected_sources(ref, kind, role)={selected_roles!r}"
        )
    if not any(kind in source["support_kinds"] for source in selected):
        allowed = {source["ref"]: source["support_kinds"] for source in selected}
        raise ValueError(f"grounding.support_kind は参照資料の support_kinds から選びます。allowed_support_kinds={allowed!r}")
    if kind == "self_preference":
        has_speech = any(source.get("kind") == "speech" for source in selected)
        has_external = any(_is_external_primary_source(source) for source in selected)
        if not has_speech or not has_external:
            raise ValueError(
                "self_preference は当回の自己の speech と、きっかけとなった外界の一次資料（本人発話・観測・実行結果など）の双方を参照する必要があります。"
            )
    if kind in PERSON_SUPPORT_KINDS:
        person_sources = [source for source in selected if source.get("role") == "person"]
        if not person_sources:
            raise ValueError("本人発言の支持には role=person の根拠参照が必要です。")
        if candidate["scope"] == "entity" and candidate["subject_hint"].startswith("person:"):
            if not any(source.get("speaker_ref") == candidate["subject_hint"] for source in person_sources):
                raise ValueError("本人発言の speaker_ref と候補の subject_hint が一致しません。")
    if kind == "self_commitment":
        if (candidate["memory_type"] != "commitment"
                or candidate["qualifiers_hint"].get("commitment_actor") != "self"
                or not any(source.get("kind") == "speech" or "autonomous_run" in source.get("usage_roles", [])
                           for source in selected)):
            raise ValueError("self_commitment は自己の応答・実行登録を根拠とする commitment_actor=self の commitment です。約束以外の単回の自己表現は episode_only に置きます。")
    if kind == "verified_result" and not any(
        source.get("kind") in {"observation", "execution", "capability_result", "autonomous_run_terminal"}
        for source in selected
    ):
        raise ValueError("verified_result には観測または実行結果の根拠が必要です。")
    if kind == "independent_events":
        cycles = {source["cycle_id"] for source in selected if source.get("cycle_id")}
        if len(cycles) < 2:
            raise ValueError("independent_events は異なる cycle の一次根拠を2件以上参照します。")


def grounded_candidate(candidate: dict[str, Any], sources: list[dict[str, Any]]) -> dict[str, Any]:
    """採用済み候補へ、検証した根拠とコードが導出した出所を保持する。"""
    result = deepcopy(candidate)
    grounding = result["grounding"]
    by_ref = {source["ref"]: source for source in sources}
    result["qualifiers_hint"]["source"] = SOURCE_BY_SUPPORT[grounding["support_kind"]]
    result["qualifiers_hint"]["grounding"] = deepcopy(grounding)
    result["qualifiers_hint"]["evidence_sources"] = [
        {key: value for key, value in by_ref[ref].items()
         if key not in {"payload", "text", "text_summary", "support_kinds", "state_update_kinds"}}
        for ref in grounding["evidence_refs"]
    ]
    return result
