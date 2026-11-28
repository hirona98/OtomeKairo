from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

from otomekairo.defaults import build_default_state
from otomekairo.llm.contracts import LLMError, validate_memory_interpretation_contract
from otomekairo.llm.prompts import (
    _build_memory_interpretation_system_prompt,
    _decision_recall_evidence_rules,
)
from otomekairo.memory.consolidator import MemoryConsolidator
from otomekairo.store.file_store import FileStore


NOW = "2026-11-28T09:00:00+09:00"


def _base_interpretation_payload(candidate: dict) -> dict:
    return {
        "episode": {
            "episode_type": "conversation",
            "episode_series_id": None,
            "primary_scope_type": "relationship",
            "primary_scope_key": "self|person:master",
            "summary_text": "マスターと今後の予定や約束について話した。",
            "outcome_text": "内容を整理した。",
            "open_loops": [],
            "salience": 0.7,
        },
        "candidate_memory_units": [candidate],
        "episode_affects": [],
        "drive_updates": [],
    }


def _commitment_candidate(**overrides) -> dict:
    candidate = {
        "memory_type": "commitment",
        "scope": "self",
        "subject_hint": "self",
        "predicate_hint": "notify",
        "object_hint": {"kind": "value", "value": "明日の9時に知らせる"},
        "qualifiers_hint": {"commitment_actor": "self"},
        "summary_text": "明日の9時に一度知らせる約束を引き受けた。",
        "evidence_text": "自己の応答で明日の9時に知らせると引き受けた。",
        "grounding": {
            "evidence_refs": ["event:speech"],
            "support_kind": "self_commitment",
            "retention": "long_term",
            "retention_reason": "履行まで保持する継続約束であるため。",
        },
        "confidence_hint": "high",
    }
    candidate.update(overrides)
    return candidate


@pytest.mark.parametrize("actor", ["self", "mutual", "other"])
def test_commitment_contract_accepts_closed_actor_values(actor):
    support_kind = "self_commitment" if actor == "self" else "person_statement"
    candidate = _commitment_candidate(
        qualifiers_hint={"commitment_actor": actor},
        grounding={
            "evidence_refs": ["event:1"],
            "support_kind": support_kind,
            "retention": "long_term",
            "retention_reason": "継続約束。",
        },
    )
    validate_memory_interpretation_contract(_base_interpretation_payload(candidate))


@pytest.mark.parametrize("qualifiers_hint", [{}, {"commitment_actor": "assistant"}, {"commitment_actor": ""}, {"commitment_actor": None}])
def test_commitment_contract_requires_valid_actor(qualifiers_hint):
    candidate = _commitment_candidate(
        qualifiers_hint=qualifiers_hint,
        grounding={
            "evidence_refs": ["event:1"],
            "support_kind": "person_statement",
            "retention": "long_term",
            "retention_reason": "継続約束。",
        },
    )
    with pytest.raises(LLMError, match="commitment_actor"):
        validate_memory_interpretation_contract(_base_interpretation_payload(candidate))


def test_non_commitment_contract_rejects_commitment_actor():
    candidate = {
        "memory_type": "fact",
        "scope": "topic",
        "subject_hint": "topic:operation",
        "predicate_hint": "plan_to_implement",
        "object_hint": {"kind": "value", "value": "システム常時稼働"},
        "qualifiers_hint": {"commitment_actor": "other"},
        "summary_text": "マスターは将来的にシステムの常時稼働運用を実現する予定である。",
        "evidence_text": "本人が将来の計画として述べた。",
        "grounding": {
            "evidence_refs": ["event:1"],
            "support_kind": "person_statement",
            "retention": "long_term",
            "retention_reason": "継続的な運用計画。",
        },
        "confidence_hint": "high",
    }
    with pytest.raises(LLMError, match="commitment_actor"):
        validate_memory_interpretation_contract(_base_interpretation_payload(candidate))


def test_self_commitment_grounding_and_session_commitment_normalization(tmp_path: Path):
    store = FileStore(tmp_path)
    consolidator = MemoryConsolidator(store=store, llm=Mock())
    resolver = consolidator.action_resolver

    sources = [
        {"ref": "event:speech", "kind": "speech", "role": "assistant", "usage_roles": ["event", "speech"],
         "event_id": "event:speech", "cycle_id": "cycle:1", "created_at": NOW, "support_kinds": ["self_commitment", "inference", "unsupported"]},
    ]
    from otomekairo.memory.grounding import grounded_candidate, validate_memory_grounding

    long_term_candidate = _commitment_candidate()
    validate_memory_grounding(long_term_candidate, sources)
    grounded = grounded_candidate(long_term_candidate, sources)
    assert grounded["qualifiers_hint"]["source"] == "self_commitment"

    normalized = resolver._normalized_candidate_memo(grounded, finished_at=NOW)
    assert normalized["status"] == "confirmed"
    assert normalized["valid_to"] is None
    assert normalized["qualifiers"]["source"] == "self_commitment"
    assert normalized["qualifiers"]["commitment_actor"] == "self"
    assert "scope_duration" not in normalized["qualifiers"]

    session_candidate = _commitment_candidate(
        qualifiers_hint={"commitment_actor": "self", "scope_duration": "session"},
    )
    session_grounded = grounded_candidate(session_candidate, sources)
    session_normalized = resolver._normalized_candidate_memo(session_grounded, finished_at=NOW)
    assert session_normalized["status"] == "inferred"
    assert session_normalized["valid_to"] is not None
    assert session_normalized["salience"] <= 0.36


def _persist_commitment(
    store: FileStore,
    consolidator: MemoryConsolidator,
    *,
    scope_type: str,
    scope_key: str,
    subject_ref: str,
    predicate: str,
    summary_text: str,
    commitment_state: str,
    qualifiers: dict,
) -> dict:
    actions = consolidator.action_resolver.resolve_memory_actions(
        memory_set_id="memory_set:default",
        finished_at=NOW,
        event_ids=["event:1"],
        cycle_ids=["cycle:1"],
        candidate={
            "memory_type": "commitment",
            "scope_type": scope_type,
            "scope_key": scope_key,
            "subject_ref": subject_ref,
            "predicate": predicate,
            "object_ref_or_value": None,
            "summary_text": summary_text,
            "status": "confirmed",
            "commitment_state": commitment_state,
            "confidence": 0.86,
            "salience": 0.78,
            "valid_from": None,
            "valid_to": None,
            "qualifiers": qualifiers,
            "reason": "検証用の約束。",
        },
    )
    store.persist_memory_actions(memory_actions=actions)
    return actions[0]["memory_unit"]


def test_reflection_drive_states_promote_only_self_and_mutual_durable_commitments(tmp_path: Path):
    store = FileStore(tmp_path)
    consolidator = MemoryConsolidator(store=store, llm=Mock())
    state = build_default_state()
    persona = state["personas"][state["selected_persona_id"]]

    self_open = _persist_commitment(
        store, consolidator,
        scope_type="self", scope_key="self", subject_ref="self", predicate="notify_morning",
        summary_text="明日の9時にマスターへ知らせる。",
        commitment_state="open",
        qualifiers={"commitment_actor": "self", "source": "self_commitment",
                    "grounding": {"support_kind": "self_commitment", "retention": "long_term"}},
    )
    self_on_hold = _persist_commitment(
        store, consolidator,
        scope_type="self", scope_key="self", subject_ref="self", predicate="check_later",
        summary_text="落ち着いたら手順の確認を再開する。",
        commitment_state="on_hold",
        qualifiers={"commitment_actor": "self", "source": "self_commitment"},
    )
    mutual_open = _persist_commitment(
        store, consolidator,
        scope_type="relationship", scope_key="self|person:master", subject_ref="self|person:master",
        predicate="talk_again",
        summary_text="マスターと後で続きを話す合意がある。",
        commitment_state="open",
        qualifiers={"commitment_actor": "mutual", "source": "explicit_statement"},
    )
    # 昇格対象外のケース: 相手側の約束、主体未設定、短期支援姿勢、完了済み
    _persist_commitment(
        store, consolidator,
        scope_type="topic", scope_key="topic:運用", subject_ref="topic:運用", predicate="plan_to_implement",
        summary_text="マスターは将来的にシステムの常時稼働運用を実現する予定である。",
        commitment_state="open",
        qualifiers={"commitment_actor": "other", "source": "explicit_statement"},
    )
    _persist_commitment(
        store, consolidator,
        scope_type="topic", scope_key="topic:身体", subject_ref="topic:身体", predicate="plan_to_create",
        summary_text="マスターは将来的にレイカの物理的な体を作成する予定である。",
        commitment_state="open",
        qualifiers={"source": "explicit_statement"},
    )
    _persist_commitment(
        store, consolidator,
        scope_type="self", scope_key="self", subject_ref="self", predicate="watch_over",
        summary_text="作業の間は静かに見守る。",
        commitment_state="open",
        qualifiers={"commitment_actor": "self", "scope_duration": "session", "source": "self_commitment"},
    )
    _persist_commitment(
        store, consolidator,
        scope_type="self", scope_key="self", subject_ref="self", predicate="done_task",
        summary_text="朝の連絡を完了した。",
        commitment_state="done",
        qualifiers={"commitment_actor": "self", "source": "self_commitment"},
    )

    result = consolidator.reflective._refresh_drive_states(
        memory_set_id="memory_set:default",
        finished_at=NOW,
        selected_persona=persona,
        affect_states=[],
        scope_support_index={},
        summary_update_index={},
    )
    assert result["result_status"] == "updated"

    drives = store.list_drive_states(
        memory_set_id="memory_set:default",
        current_time=NOW,
        kinds=("follow_through", "resume_when_ready"),
        limit=10,
    )
    by_unit = {drive["supporting_memory_unit_ids"][0]: drive for drive in drives}
    assert set(by_unit) == {
        self_open["memory_unit_id"],
        self_on_hold["memory_unit_id"],
        mutual_open["memory_unit_id"],
    }
    assert by_unit[self_open["memory_unit_id"]]["drive_kind"] == "follow_through"
    assert by_unit[self_on_hold["memory_unit_id"]]["drive_kind"] == "resume_when_ready"
    assert by_unit[mutual_open["memory_unit_id"]]["drive_kind"] == "follow_through"

    # 履行完了に遷移すると drive_states から外れる
    after_done = deepcopy(self_open)
    after_done["commitment_state"] = "done"
    store.persist_memory_actions(memory_actions=[
        consolidator.action_resolver.build_memory_action(
            operation="refine",
            memory_set_id="memory_set:default",
            finished_at=NOW,
            memory_unit=after_done,
            related_memory_unit_ids=[],
            before_snapshot=self_open,
            after_snapshot=after_done,
            reason="完了した。",
            event_ids=["event:2"],
        )
    ])
    consolidator.reflective._refresh_drive_states(
        memory_set_id="memory_set:default",
        finished_at=NOW,
        selected_persona=persona,
        affect_states=[],
        scope_support_index={},
        summary_update_index={},
    )
    drives_after = store.list_drive_states(
        memory_set_id="memory_set:default",
        current_time=NOW,
        kinds=("follow_through", "resume_when_ready"),
        limit=10,
    )
    assert self_open["memory_unit_id"] not in {drive["supporting_memory_unit_ids"][0] for drive in drives_after}


def test_prompts_align_with_commitment_actor_and_fact_boundary():
    interpretation_prompt = _build_memory_interpretation_system_prompt()
    assert "qualifiers_hint.commitment_actor" in interpretation_prompt
    assert "self / mutual / other" in interpretation_prompt
    assert "将来の計画・見通し・方針" in interpretation_prompt

    decision_rules = _decision_recall_evidence_rules()
    assert "qualifiers.scope_duration=session" in decision_rules
    assert "qualifiers.commitment_actor" in decision_rules
    assert "qualifiers.source=assistant_response" not in decision_rules
