from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from otomekairo.llm.client import LLMClient
from otomekairo.llm.contexts import CurrentInput, DecisionContext
from otomekairo.llm.contracts import LLMError
from otomekairo.memory.consolidator import MemoryConsolidator
from otomekairo.memory.correction import MemoryCorrectionReconciler
from otomekairo.recall.selection import RecallSelectionMixin
from otomekairo.service.app import OtomeKairoService
from otomekairo.service.input.periodic_thought_topic import ServiceInputPeriodicThoughtTopicMixin


def test_non_user_decision_fresh_visual_reuse_violation_raises_instead_of_noop() -> None:
    client = LLMClient()
    context = DecisionContext(
        input_text="",
        current_input=CurrentInput(
            sender_kind="system",
            sender_ref=None,
            source_kind="background_thinking",
            response_target_refs=(),
            text="",
            interaction_context=None,
        ),
        trigger_kind="background_thinking",
        recent_turns=[],
        time_context={},
        affect_context={},
        drive_state_summary=None,
        foreground_world_state=None,
        activity_context=None,
        ongoing_action_summary=None,
        autonomous_run_summaries=None,
        capability_decision_view=[
            {
                "id": "vision.capture",
                "available": True,
                "vision_sources": [{"vision_source_id": "vision_source:cam-1", "available": True}],
                "fresh_world_state_by_vision_source": {
                    "vision_source:cam-1": {"summary_text": "机が見える", "observed_at": "2026-11-22T12:00:00+09:00"},
                },
            }
        ],
        initiative_context=None,
        capability_result_context=None,
        current_visual_observations=[],
        self_state_context=None,
        relationship_context=None,
        prediction_error_context=None,
        default_mode_context=None,
        workspace_context=None,
        recall_hint={},
        recall_pack={},
    )
    payload = {
        "kind": "capability_request",
        "reason_code": "observe",
        "reason_summary": "確認したい",
        "requires_confirmation": False,
        "pending_intent": None,
        "capability_request": {
            "capability_id": "vision.capture",
            "input": {"vision_source_id": "vision_source:cam-1"},
            "goal_summary": "確認",
        },
        "autonomous_run": None,
        "speech_text": None,
        "foreground_selection": None,
        "target_stances": [{"target": "self_activity", "stance": "advance", "reason_summary": "確認"}],
    }

    with pytest.raises(LLMError):
        client._validate_decision_contract_for_context(payload=payload, context=context)
    assert payload["kind"] == "capability_request"


def test_correction_selection_preserves_concrete_validator_error() -> None:
    consolidator = MemoryConsolidator.__new__(MemoryConsolidator)
    selection = consolidator._memory_interpretation_correction_selection(
        {"correction_status": "invalid_status", "selected_targets": []}
    )
    assert selection == {"correction_status": "invalid_status", "selected_targets": []}

    reconciler = MemoryCorrectionReconciler(store=Mock(), action_resolver=Mock())
    actions, trace = reconciler.run(
        context={
            "targets": [{"memory_unit_id": "memory_unit:1"}],
            "selection": selection,
            "event_ids": [],
            "cycle_ids": [],
        },
        finished_at="2026-11-22T12:00:00+09:00",
    )
    assert actions == []
    assert trace["result_status"] == "failed"
    assert trace["failure_reason"] != "memory_interpretation の訂正選定がありません。"
    assert "correction_status" in trace["failure_reason"]


@pytest.mark.parametrize("selected_targets, expected", [
    ([], "skipped"),
    ([{"revision_id": "revision:1", "memory_unit_id": "memory_unit:1", "reason_summary": "fixture"}], "failed"),
])
def test_correction_validates_selection_even_without_candidates(selected_targets, expected) -> None:
    consolidator = MemoryConsolidator.__new__(MemoryConsolidator)
    context = consolidator._build_correction_context(
        input_text="fixture", speech_payload=None, decision={}, event_ids=[],
        cycle_id="cycle:test", prepared={"targets": []},
        interpretation={"correction_status": "no_correction", "selected_targets": selected_targets},
    )
    reconciler = MemoryCorrectionReconciler(store=Mock(), action_resolver=Mock())
    actions, trace = reconciler.run(context=context, finished_at="2026-11-22T12:00:00+09:00")

    assert actions == []
    assert trace["result_status"] == expected
    if expected == "failed":
        assert "selected_targets" in trace["failure_reason"]


def test_mcp_tool_name_and_capability_decision_view_are_not_truncated(tmp_path) -> None:
    service = OtomeKairoService(tmp_path)
    long_tool_name = "mcp_tool_" + ("very_long_identifier_segment_" * 6)
    assert len(long_tool_name) > 120
    normalized = service._normalize_hello_mcp_tools(
        [{"name": long_tool_name, "description": "desc", "inputSchema": {"type": "object"}}]
    )
    assert normalized[0]["name"] == long_tool_name

    inspected = service._inspection_mcp_tools(normalized)
    assert inspected[0]["name"] == long_tool_name

    decision_view = service._build_capability_decision_view(
        state=service.store.read_state(),
        current_time="2026-11-22T12:00:00+09:00",
    )
    assert decision_view
    for item in decision_view:
        assert "…" not in item["what_it_does"]
        for entry in item["when_to_use"] + item["do_not_use_when"]:
            assert "…" not in entry
        if item["required_input"] is not None:
            assert "…" not in item["required_input"]


def test_periodic_thought_topic_snapshot_queries_due_once_and_returns_detached_copy() -> None:
    class _TopicHolder(ServiceInputPeriodicThoughtTopicMixin):
        def __init__(self) -> None:
            self._runtime_state_lock = threading.RLock()
            self._wake_runtime_state = {"periodic_thought_topic_last_attended_at": {"topic:a": "2026-11-22T09:00:00+09:00"}}
            self.store = SimpleNamespace(list_autonomous_runs=Mock(return_value=[]))

    holder = _TopicHolder()
    snapshot_map = holder._periodic_thought_topic_last_attended_map()
    snapshot_map["topic:mutated"] = "2026-11-22T10:00:00+09:00"
    assert "topic:mutated" not in holder._wake_runtime_state["periodic_thought_topic_last_attended_at"]

    state = {
        "selected_memory_set_id": "memory_set:default",
        "periodic_thought_topics": [
            {"topic_id": "topic:a", "enabled": True, "topic_summary": "A", "cooldown_minutes": 60},
            {"topic_id": "topic:b", "enabled": True, "topic_summary": "B", "cooldown_minutes": 60},
            {"topic_id": "topic:c", "enabled": True, "topic_summary": "C", "cooldown_minutes": 60},
        ],
    }
    snapshot = holder._periodic_thought_topic_runtime_snapshot(
        state=state,
        current_time="2026-11-22T12:00:00+09:00",
    )
    assert len(snapshot) == 3
    assert holder.store.list_autonomous_runs.call_count == 1


def test_recall_build_conflicts_deduplicates_non_conflicting_compare_keys() -> None:
    class _Selector(RecallSelectionMixin):
        def __init__(self) -> None:
            self.store = SimpleNamespace(
                find_memory_units_for_compare=Mock(
                    return_value=[{"memory_unit_id": "memory_unit:1", "status": "active", "object_ref_or_value": "tea"}]
                )
            )

    selector = _Selector()
    item = {
        "memory_type": "preference",
        "scope_type": "entity",
        "scope_key": "person:1",
        "subject_ref": "person:1",
        "predicate": "likes",
    }
    conflicts = selector._build_conflicts(
        memory_set_id="memory_set:default",
        selected_memory_items=[dict(item), dict(item), dict(item)],
    )
    assert conflicts == []
    assert selector.store.find_memory_units_for_compare.call_count == 1
