from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from otomekairo.defaults import build_default_state
from otomekairo.llm.client import LLMClient
from otomekairo.llm.contracts import LLMError, validate_memory_interpretation_contract
from otomekairo.llm.prompts import (
    _build_memory_interpretation_system_prompt,
    _decision_recall_evidence_rules,
)
from otomekairo.memory.commitment_updates import TERMINAL_COMMITMENT_SALIENCE_CAP
from otomekairo.memory.consolidator import MemoryConsolidator
from otomekairo.memory.drive_state import derive_commitment_drive_states, drive_persona_key, list_current_drive_states
from otomekairo.store.file_store import FileStore


NOW = "2026-11-28T09:00:00+09:00"
LATER = "2026-11-28T09:05:00+09:00"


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
        "commitment_updates": [],
        "episode_affects": [],
        "interest_updates": {"create": [], "update": [], "end": []},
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


def _provider_response(payload: dict) -> str:
    wire = deepcopy(payload)
    for candidate in wire["candidate_memory_units"]:
        candidate["qualifiers_hint"] = json.dumps(candidate["qualifiers_hint"], ensure_ascii=False)
    return json.dumps(wire, ensure_ascii=False)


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


@pytest.mark.parametrize("terminal_state", ["done", "cancelled"])
def test_commitment_candidate_rejects_terminal_state_in_favor_of_commitment_updates(terminal_state):
    candidate = _commitment_candidate(
        qualifiers_hint={"commitment_actor": "self", "commitment_state": terminal_state},
    )
    with pytest.raises(LLMError, match="commitment_updates"):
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
         "event_id": "event:speech", "cycle_id": "cycle:1", "created_at": NOW,
         "support_kinds": ["self_commitment", "inference", "unsupported"],
         "state_update_kinds": ["commitment_update", "interest_end"]},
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


def test_commitment_drive_states_derive_immediately_from_durable_self_and_mutual_commitments(tmp_path: Path):
    store = FileStore(tmp_path)
    consolidator = MemoryConsolidator(store=store, llm=Mock())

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
    # 導出対象外: 相手側の約束、主体未設定、短期支援姿勢、完了済み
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

    # 内省を走らせずに即座に正本から導出される
    drives = derive_commitment_drive_states(
        store=store,
        memory_set_id="memory_set:default",
        current_time=NOW,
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

    # 履行完了に遷移すると内省なしで即座に drive_states から外れる
    after_done = deepcopy(self_open)
    after_done["commitment_state"] = "done"
    store.persist_memory_actions(memory_actions=[
        consolidator.action_resolver.build_memory_action(
            operation="refine",
            memory_set_id="memory_set:default",
            finished_at=LATER,
            memory_unit=after_done,
            related_memory_unit_ids=[],
            before_snapshot=self_open,
            after_snapshot=after_done,
            reason="完了した。",
            event_ids=["event:2"],
        )
    ])
    drives_after = derive_commitment_drive_states(
        store=store,
        memory_set_id="memory_set:default",
        current_time=LATER,
        limit=10,
    )
    assert self_open["memory_unit_id"] not in {drive["supporting_memory_unit_ids"][0] for drive in drives_after}


def test_turn_consolidation_completes_commitment_via_self_speech_and_clears_follow_through(tmp_path: Path, monkeypatch):
    store = FileStore(tmp_path)
    state = build_default_state()
    state["model_presets"][state["selected_model_preset_id"]]["model"] = "provider/test"
    memory_set_id = state["selected_memory_set_id"]

    # Turn 1: カズトシがヒロナへの伝言を依頼し、レイカが承諾
    t1_events = [
        {
            "event_id": "event:req", "cycle_id": "cycle:req", "memory_set_id": memory_set_id,
            "kind": "conversation_input", "role": "person", "created_at": NOW,
            "speaker_ref": "person:kazutoshi", "participant_refs": ["person:kazutoshi"],
            "text": "赤いボール持って僕の家に来るように伝えておいて",
        },
        {
            "event_id": "event:req-dec", "cycle_id": "cycle:req", "memory_set_id": memory_set_id,
            "kind": "decision", "role": "system", "created_at": NOW,
        },
        {
            "event_id": "event:req-speech", "cycle_id": "cycle:req", "memory_set_id": memory_set_id,
            "kind": "speech", "role": "assistant", "created_at": NOW, "speaker_ref": "self",
            "text": "承知しました。ヒロナさんが戻り次第伝えておきますね。",
        },
    ]
    store.append_events(events=t1_events)

    t1_payload = {
        "episode": {
            "episode_type": "conversation", "episode_series_id": None,
            "primary_scope_type": "relationship", "primary_scope_key": "self|person:kazutoshi",
            "summary_text": "カズトシからヒロナへの伝言を預かった。",
            "outcome_text": "帰宅後に伝えると約束した。",
            "open_loops": ["ヒロナへの伝言の伝達"], "salience": 0.85,
        },
        "candidate_memory_units": [{
            "memory_type": "commitment", "scope": "relationship",
            "subject_hint": "self|person:kazutoshi", "predicate_hint": "relay_message_to",
            "object_hint": {"kind": "value", "value": "ヒロナへ：赤いボールを持って家に来るように"},
            "qualifiers_hint": {"commitment_actor": "self"},
            "summary_text": "ヒロナが戻り次第、カズトシからの伝言を伝える約束をした。",
            "evidence_text": "カズトシの依頼に対し、自己が応答で伝言を引き受けた。",
            "grounding": {
                "evidence_refs": ["event:req", "event:req-speech"],
                "support_kind": "self_commitment",
                "retention": "long_term",
                "retention_reason": "履行まで保持する約束であるため。",
            },
            "confidence_hint": "high",
        }],
        "commitment_updates": [],
        "episode_affects": [],
        "interest_updates": {"create": [], "update": [], "end": []},
        "correction_status": "no_correction",
        "selected_targets": [],
    }

    completion = Mock(return_value=_provider_response(t1_payload))
    monkeypatch.setattr("otomekairo.llm.client.complete_text", completion)
    consolidator = MemoryConsolidator(store=store, llm=LLMClient())

    trace1, _ = consolidator.consolidate_turn(
        state=state, cycle_id="cycle:req", finished_at=NOW,
        input_text=t1_events[0]["text"], recall_hint={}, correction_candidate_memory_unit_ids=[],
        decision={"kind": "speech", "reason_summary": "伝言を引き受ける。"},
        speech_payload={"speech_text": t1_events[2]["text"]},
        events=t1_events,
        memory_context={
            "current_input": {"sender_ref": "person:kazutoshi"},
            "people_context": [{"person_ref": "person:kazutoshi", "display_name": "カズトシ"}],
            "person_utterances": [t1_events[0]],
        },
    )
    assert completion.call_count == 1
    assert trace1["turn_consolidation_status"] == "succeeded"
    unit_id, = trace1["updated_memory_unit_ids"]

    # 承諾直後に内省なしで follow_through が立ち上がる
    drives_before = list_current_drive_states(
        store=store, memory_set_id=memory_set_id, current_time=NOW,
        persona_key=drive_persona_key(state), include_interests=True,
    )
    assert len(drives_before) == 1
    assert drives_before[0]["drive_kind"] == "follow_through"
    assert drives_before[0]["supporting_memory_unit_ids"] == [unit_id]

    # Turn 2: 別人物のヒロナが帰宅（「ただいま」）し、レイカが自己の speech で伝言を履行
    t2_events = [
        {
            "event_id": "event:home", "cycle_id": "cycle:home", "memory_set_id": memory_set_id,
            "kind": "conversation_input", "role": "person", "created_at": LATER,
            "speaker_ref": "person:hirona", "participant_refs": ["person:hirona"],
            "text": "ただいま",
        },
        {
            "event_id": "event:home-dec", "cycle_id": "cycle:home", "memory_set_id": memory_set_id,
            "kind": "decision", "role": "system", "created_at": LATER,
        },
        {
            "event_id": "event:home-speech", "cycle_id": "cycle:home", "memory_set_id": memory_set_id,
            "kind": "speech", "role": "assistant", "created_at": LATER, "speaker_ref": "self",
            "text": "おかえりなさい。カズトシさんから「赤いボールを持って家に来るように」と伝言を預かっていますよ。",
        },
    ]
    store.append_events(events=t2_events)

    t2_payload = {
        "episode": {
            "episode_type": "conversation", "episode_series_id": None,
            "primary_scope_type": "relationship", "primary_scope_key": "self|person:hirona",
            "summary_text": "帰宅したヒロナへカズトシからの伝言を伝えた。",
            "outcome_text": "伝言の履行を完了した。",
            "open_loops": [], "salience": 0.7,
        },
        "candidate_memory_units": [],
        "commitment_updates": [
            {
                "memory_unit_id": unit_id,
                "evidence_refs": ["event:home-speech"],
                "reason_summary": "帰宅したヒロナへ応答で伝言を直接伝え終えた。",
                "commitment_state": "done",
                "summary_text": "帰宅したヒロナへ、カズトシからの伝言を伝えた。",
            },
            # 不正項目（未知ID）は暗黙補正せず rejected に記録され、正常項目だけ適用される
            {
                "memory_unit_id": "memory_unit:unknown",
                "evidence_refs": ["event:home-dec"],
                "reason_summary": "存在しない約束。",
                "commitment_state": "done",
                "summary_text": "無効な更新。",
            },
        ],
        "episode_affects": [],
        "interest_updates": {"create": [], "update": [], "end": []},
        "correction_status": "no_correction",
        "selected_targets": [],
    }
    completion.reset_mock()
    completion.return_value = _provider_response(t2_payload)

    trace2, _ = consolidator.consolidate_turn(
        state=state, cycle_id="cycle:home", finished_at=LATER,
        input_text=t2_events[0]["text"], recall_hint={}, correction_candidate_memory_unit_ids=[],
        decision={"kind": "speech", "reason_summary": "伝言を伝える。"},
        speech_payload={"speech_text": t2_events[2]["text"]},
        events=t2_events,
        memory_context={
            "current_input": {"sender_ref": "person:hirona"},
            "people_context": [{"person_ref": "person:hirona", "display_name": "ヒロナ"}],
            "person_utterances": [t2_events[0]],
        },
    )
    # 1回の LLM 呼び出しで完了（追加呼び出しゼロ）
    assert completion.call_count == 1
    # 入力に別人物との未完了約束も active_commitments として渡されている
    request_payload = json.loads(completion.call_args.kwargs["messages"][1]["content"].splitlines()[1])
    assert [item["memory_unit_id"] for item in request_payload["memory_context"]["active_commitments"]] == [unit_id]
    speech_source = next(item for item in request_payload["memory_context"]["evidence_sources"] if item["ref"] == "event:home-speech")
    assert speech_source["state_update_kinds"] == ["commitment_update", "interest_end"]
    dec_source = next(item for item in request_payload["memory_context"]["evidence_sources"] if item["ref"] == "event:home-dec")
    assert dec_source["state_update_kinds"] == []

    assert trace2["commitment_state_update"]["result_status"] == "updated"
    assert trace2["commitment_state_update"]["applied"][0]["memory_unit_id"] == unit_id
    assert trace2["commitment_state_update"]["applied"][0]["commitment_state"] == "done"
    assert len(trace2["commitment_state_update"]["rejected"]) == 1
    assert trace2["commitment_state_update"]["rejected"][0]["memory_unit_id"] == "memory_unit:unknown"

    updated_unit, = store.list_memory_units_by_id(memory_set_id=memory_set_id, memory_unit_ids=[unit_id])
    assert updated_unit["commitment_state"] == "done"
    assert updated_unit["salience"] <= TERMINAL_COMMITMENT_SALIENCE_CAP

    # 完了直後に内省なしで follow_through が即座に消える
    assert list_current_drive_states(
        store=store, memory_set_id=memory_set_id, current_time=LATER,
        persona_key=drive_persona_key(state), include_interests=True,
    ) == []


def test_commitment_updates_reject_no_state_change_and_system_decision_evidence(tmp_path: Path, monkeypatch):
    store = FileStore(tmp_path)
    state = build_default_state()
    state["model_presets"][state["selected_model_preset_id"]]["model"] = "provider/test"
    memory_set_id = state["selected_memory_set_id"]
    consolidator = MemoryConsolidator(store=store, llm=LLMClient())
    existing = _persist_commitment(
        store, consolidator,
        scope_type="self", scope_key="self", subject_ref="self", predicate="notify",
        summary_text="後で知らせる。", commitment_state="open",
        qualifiers={"commitment_actor": "self", "source": "self_commitment"},
    )
    events = [
        {
            "event_id": "event:bg", "cycle_id": "cycle:bg", "memory_set_id": memory_set_id,
            "kind": "background_thinking", "role": "system", "created_at": LATER, "text": "定期思考。",
        },
        {
            "event_id": "event:bg-dec", "cycle_id": "cycle:bg", "memory_set_id": memory_set_id,
            "kind": "decision", "role": "system", "created_at": LATER,
        },
    ]
    store.append_events(events=events)
    payload = {
        "episode": {
            "episode_type": "background_thinking", "episode_series_id": None,
            "primary_scope_type": "self", "primary_scope_key": "self",
            "summary_text": "静観を継続した。", "outcome_text": None,
            "open_loops": [], "salience": 0.3,
        },
        "candidate_memory_units": [],
        "commitment_updates": [
            {
                "memory_unit_id": existing["memory_unit_id"],
                "evidence_refs": ["event:bg-dec"],
                "reason_summary": "待機を継続している。",
                "commitment_state": "open",
                "summary_text": "後で知らせる。",
            },
        ],
        "episode_affects": [],
        "interest_updates": {"create": [], "update": [], "end": []},
        "correction_status": "no_correction",
        "selected_targets": [],
    }
    monkeypatch.setattr("otomekairo.llm.client.complete_text", Mock(return_value=_provider_response(payload)))
    trace, _ = consolidator.consolidate_turn(
        state=state, cycle_id="cycle:bg", finished_at=LATER,
        input_text="定期思考。", recall_hint={}, correction_candidate_memory_unit_ids=[],
        decision={"kind": "noop", "reason_summary": "静観。"}, speech_payload=None,
        events=events,
        memory_context={"trigger_kind": "background_thinking", "input_event_kind": "background_thinking", "input_event_role": "system"},
    )
    assert trace["commitment_state_update"]["result_status"] == "rejected"
    assert trace["commitment_state_update"]["applied"] == []
    assert len(trace["commitment_state_update"]["rejected"]) == 1


def test_prompts_align_with_commitment_updates_and_interest_updates_boundary():
    interpretation_prompt = _build_memory_interpretation_system_prompt()
    assert "qualifiers_hint.commitment_actor" in interpretation_prompt
    assert "self / mutual / other" in interpretation_prompt
    assert "将来の計画・見通し・方針" in interpretation_prompt
    assert "commitment_updates" in interpretation_prompt
    assert "interest_updates" in interpretation_prompt
    assert "state_update_kinds" in interpretation_prompt
    assert "active_commitments" in interpretation_prompt

    decision_rules = _decision_recall_evidence_rules()
    assert "qualifiers.scope_duration=session" in decision_rules
    assert "qualifiers.commitment_actor" in decision_rules
    assert "qualifiers.source=assistant_response" not in decision_rules


@pytest.mark.parametrize("terminal_state", ["done", "cancelled"])
def test_new_commitment_candidate_does_not_reopen_or_supersede_terminal_commitment(
    tmp_path: Path,
    terminal_state: str,
):
    store = FileStore(tmp_path)
    state = build_default_state()
    memory_set_id = state["selected_memory_set_id"]
    consolidator = MemoryConsolidator(store=store, llm=LLMClient())
    completed = _persist_commitment(
        store,
        consolidator,
        scope_type="relationship",
        scope_key="self|person:1",
        subject_ref="self",
        predicate="talk_again",
        summary_text="自分とマスターが後で続きを話す流れは終了している。",
        commitment_state=terminal_state,
        qualifiers={"commitment_actor": "mutual", "source": "inference"},
    )
    resolver = consolidator.action_resolver
    actions = resolver.resolve_memory_actions(
        memory_set_id=memory_set_id,
        finished_at=LATER,
        event_ids=[],
        cycle_ids=["cycle:new"],
        candidate={
            "memory_type": "commitment",
            "scope_type": "relationship",
            "scope_key": "self|person:1",
            "subject_ref": "self",
            "predicate": "talk_again",
            "object_ref_or_value": "topic:test",
            "summary_text": "自分とマスターが別の話の続きを話す流れが残っている。",
            "status": "inferred",
            "commitment_state": "open",
            "confidence": 0.74,
            "salience": 0.88,
            "valid_from": None,
            "valid_to": None,
            "qualifiers": {"commitment_actor": "mutual", "source": "inference", "replace_prior": True},
            "reason": "新しい約束を作成するため。",
        },
    )
    assert [action["operation"] for action in actions] == ["create"]
    assert actions[0]["memory_unit_id"] != completed["memory_unit_id"]
    store.persist_memory_actions(memory_actions=actions)

    stored_units = {
        unit["memory_unit_id"]: unit
        for unit in store.list_memory_units_by_id(
            memory_set_id=memory_set_id,
            memory_unit_ids=[completed["memory_unit_id"], actions[0]["memory_unit_id"]],
        )
    }
    assert stored_units[completed["memory_unit_id"]]["commitment_state"] == terminal_state
    assert stored_units[completed["memory_unit_id"]]["status"] == "confirmed"
    assert stored_units[actions[0]["memory_unit_id"]]["commitment_state"] == "open"
