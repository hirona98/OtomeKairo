from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from otomekairo.llm.contexts import CurrentInput, PersonaContext
from otomekairo.llm.prompts import (
    _compact_recall_pack,
    build_input_interpretation_messages,
)
from otomekairo.memory.utils import (
    format_elapsed_duration_ja,
    format_relative_age_label,
    llm_local_date_label,
    llm_local_datetime_label,
)
from otomekairo.recall.builder import RecallBuilder
from otomekairo.service.app import OtomeKairoService
from otomekairo.service.input.activity import ServiceInputActivityMixin


def _seed_turn_event(
    service: OtomeKairoService,
    *,
    memory_set_id: str,
    created_at: str,
    role: str,
    kind: str,
    text: str,
    interaction_ref: str = "interaction:direct:person:1",
    speaker_ref: str | None = "person:1",
    participant_refs: list[str] | None = None,
) -> str:
    cycle_id = service.store.allocate_id("cycle")
    event_id = service.store.allocate_id("event")
    service.store.persist_cycle_records(
        events=[
            {
                "event_id": event_id,
                "cycle_id": cycle_id,
                "memory_set_id": memory_set_id,
                "kind": kind,
                "role": role,
                "text": text,
                "interaction_ref": interaction_ref,
                "speaker_ref": speaker_ref,
                "participant_refs": ["person:1"] if participant_refs is None else participant_refs,
                "created_at": created_at,
            }
        ],
        retrieval_run={
            "cycle_id": cycle_id,
            "selected_memory_set_id": memory_set_id,
            "started_at": created_at,
            "finished_at": created_at,
            "result_status": "succeeded",
        },
        cycle_summary={
            "cycle_id": cycle_id,
            "server_id": "server:test",
            "trigger_kind": "user_message",
            "started_at": created_at,
            "finished_at": created_at,
            "selected_persona_id": "persona:default",
            "selected_memory_set_id": memory_set_id,
            "selected_model_preset_id": "model_preset:default",
            "result_kind": "speech",
            "failed": False,
        },
        cycle_trace={
            "cycle_id": cycle_id,
            "cycle_summary": {
                "started_at": created_at,
                "selected_memory_set_id": memory_set_id,
            },
        },
    )
    return event_id


def _visual_record(
    *,
    visual_id: str,
    memory_set_id: str,
    observed_at: str,
    source_kind: str = "camera",
    vision_source_id: str = "vision_source:cam1",
    source_label: str = "正面カメラ",
    importance_score: float = 0.4,
    duplicate_group_id: str | None = None,
    summary: str | None = None,
) -> dict:
    text = summary or f"視覚観測 {visual_id} ({observed_at})"
    return {
        "visual_observation_id": visual_id,
        "memory_set_id": memory_set_id,
        "cycle_id": f"cycle:{visual_id}",
        "observed_at": observed_at,
        "source_kind": source_kind,
        "source_owner": "self" if source_kind == "camera" else "user_environment",
        "source_label": source_label,
        "vision_source_id": vision_source_id,
        "image_input_kind": "vision_capture_result",
        "detailed_summary_text": text,
        "confidence_hint": "medium",
        "scene_entities": [],
        "activity_labels": [],
        "environment_labels": [],
        "uncertainty_notes": [],
        "redaction_notes": [],
        "related_cycle_id": f"cycle:{visual_id}",
        "related_episode_id": None,
        "duplicate_group_id": duplicate_group_id,
        "importance_score": importance_score,
        "retention_status": "active",
        "index": {
            "short_summary_text": text,
            "searchable_terms": [source_label],
            "embedding_text": text,
        },
        "client_context_summary": {},
    }


def test_runtime_session_lifecycle_interrupted_recovery_and_memory_set_isolation(tmp_path: Path) -> None:
    service = OtomeKairoService(tmp_path)
    store = service.store

    # 1 回目: 正常終了
    first = store.start_runtime_session(started_at="2026-12-10T20:00:00+09:00")
    assert first["session_id"].startswith("runtime_session:")
    assert first["status"] == "active"
    store.touch_runtime_session(session_id=first["session_id"], seen_at="2026-12-10T23:00:00+09:00")
    ended_first = store.end_runtime_session(
        session_id=first["session_id"],
        ended_at="2026-12-10T23:33:16+09:00",
        end_reason="signal=SIGTERM",
    )
    assert ended_first["status"] == "ended"
    assert ended_first["ended_at"] == "2026-12-10T23:33:16+09:00"
    assert ended_first["end_reason"] == "signal=SIGTERM"

    # 終了済みセッションへの touch / end は明示的に失敗する
    with pytest.raises(RuntimeError, match="Active runtime session not found"):
        store.touch_runtime_session(session_id=first["session_id"], seen_at="2026-12-10T23:35:00+09:00")

    # 2 回目: 異常終了（end されず残存）
    second = store.start_runtime_session(started_at="2026-12-14T21:31:07+09:00")
    store.touch_runtime_session(session_id=second["session_id"], seen_at="2026-12-14T21:47:27+09:00")

    # 3 回目起動時、未終了の 2 回目が interrupted へ遷移し last_seen_at を保持する
    third = store.start_runtime_session(started_at="2026-12-22T20:47:33+09:00")
    sessions = store.list_recent_runtime_sessions(limit=5)
    assert [item["session_id"] for item in sessions] == [
        third["session_id"],
        second["session_id"],
        first["session_id"],
    ]
    assert sessions[0]["status"] == "active"
    assert sessions[1]["status"] == "interrupted"
    assert sessions[1]["ended_at"] is None
    assert sessions[1]["last_seen_at"] == "2026-12-14T21:47:27+09:00"
    assert sessions[2]["status"] == "ended"

    # memory_set の複製・削除は memory_set 横断の runtime_sessions に干渉しない
    store.clone_memory_set_records(
        source_memory_set_id="memory_set:default",
        target_memory_set_id="memory_set:clone",
    )
    store.delete_memory_set_records("memory_set:clone")
    assert len(store.list_recent_runtime_sessions(limit=5)) == 3


def test_service_runtime_session_throttled_touch_and_end(tmp_path: Path) -> None:
    service = OtomeKairoService(tmp_path)
    timestamps = iter(
        [
            "2026-12-22T20:47:33+09:00",
            "2026-12-22T20:52:33+09:00",
            "2026-12-22T21:00:00+09:00",
        ]
    )
    service._now_iso = lambda: next(timestamps)

    started = service.begin_runtime_session()
    assert started["status"] == "active"

    # スロットル間隔内は DB 更新をスキップ
    service.touch_runtime_session(min_interval_seconds=300.0)
    assert service.store.list_recent_runtime_sessions(limit=1)[0]["last_seen_at"] == "2026-12-22T20:47:33+09:00"

    # 即時更新は反映
    service.touch_runtime_session(min_interval_seconds=0.0)
    assert service.store.list_recent_runtime_sessions(limit=1)[0]["last_seen_at"] == "2026-12-22T20:52:33+09:00"

    ended = service.end_runtime_session(reason="keyboard_interrupt")
    assert ended is not None
    assert ended["status"] == "ended"
    assert ended["ended_at"] == "2026-12-22T21:00:00+09:00"
    assert ended["end_reason"] == "keyboard_interrupt"
    assert service.end_runtime_session(reason="duplicate") is None


def test_conversation_sessions_segment_across_long_gaps_and_multiple_turns(tmp_path: Path) -> None:
    service = OtomeKairoService(tmp_path)
    state = service.store.read_state()
    memory_set_id = state["selected_memory_set_id"]

    # 20 日前の会話（2 ターン）
    _seed_turn_event(
        service, memory_set_id=memory_set_id, created_at="2026-12-02T20:00:00+09:00",
        role="person", kind="conversation_input", text="こんばんは。",
    )
    _seed_turn_event(
        service, memory_set_id=memory_set_id, created_at="2026-12-02T20:01:00+09:00",
        role="assistant", kind="speech", text="こんばんは。",
    )
    # 12 日前の会話（3 ターン）
    _seed_turn_event(
        service, memory_set_id=memory_set_id, created_at="2026-12-10T21:20:00+09:00",
        role="person", kind="conversation_input", text="今日は疲れたよ。",
    )
    _seed_turn_event(
        service, memory_set_id=memory_set_id, created_at="2026-12-10T21:25:00+09:00",
        role="assistant", kind="speech", text="お疲れさまでした。",
    )
    _seed_turn_event(
        service, memory_set_id=memory_set_id, created_at="2026-12-10T21:31:22+09:00",
        role="person", kind="conversation_input", text="また今度ね。",
    )
    # 今回の会話（数分前、2 ターン済み）
    _seed_turn_event(
        service, memory_set_id=memory_set_id, created_at="2026-12-22T20:48:19+09:00",
        role="person", kind="conversation_input", text="ただいま。間が空いちゃったね。",
    )
    _seed_turn_event(
        service, memory_set_id=memory_set_id, created_at="2026-12-22T20:48:40+09:00",
        role="assistant", kind="speech", text="おかえりなさい。",
    )

    timeline = service.store.load_conversation_timeline(
        memory_set_id=memory_set_id,
        before_iso="2026-12-22T20:51:00+09:00",
        gap_minutes=30,
        interaction_ref="interaction:direct:person:1",
        limit=5,
    )
    sessions = timeline["sessions"]
    assert len(sessions) == 3
    assert sessions[0] == {
        "started_at": "2026-12-22T20:48:19+09:00",
        "last_turn_at": "2026-12-22T20:48:40+09:00",
        "turn_count": 2,
        "participation": "two_way",
    }
    assert sessions[1] == {
        "started_at": "2026-12-10T21:20:00+09:00",
        "last_turn_at": "2026-12-10T21:31:22+09:00",
        "turn_count": 3,
        "participation": "two_way",
    }
    assert sessions[2] == {
        "started_at": "2026-12-02T20:00:00+09:00",
        "last_turn_at": "2026-12-02T20:01:00+09:00",
        "turn_count": 2,
        "participation": "two_way",
    }


def test_temporal_context_formatting_and_self_activity_isolation(tmp_path: Path) -> None:
    service = OtomeKairoService(tmp_path)
    state = service.store.read_state()
    memory_set_id = state["selected_memory_set_id"]

    # 稼働セッション履歴
    s1 = service.store.start_runtime_session(started_at="2026-12-10T20:00:00+09:00")
    service.store.end_runtime_session(
        session_id=s1["session_id"],
        ended_at="2026-12-10T23:33:16+09:00",
        end_reason="signal=SIGTERM",
    )
    s2 = service.store.start_runtime_session(started_at="2026-12-14T21:31:07+09:00")
    service.store.touch_runtime_session(session_id=s2["session_id"], seen_at="2026-12-14T21:47:27+09:00")
    service.store.start_runtime_session(started_at="2026-12-22T20:47:33+09:00")

    # 会話履歴
    _seed_turn_event(
        service, memory_set_id=memory_set_id, created_at="2026-12-10T21:31:22+09:00",
        role="person", kind="conversation_input", text="またね。",
    )
    _seed_turn_event(
        service, memory_set_id=memory_set_id, created_at="2026-12-22T20:48:19+09:00",
        role="person", kind="conversation_input", text="ただいま。",
    )

    # 視覚観測履歴
    service.store.persist_observations(
        visual_records=[
            _visual_record(
                visual_id="visual_observation:1",
                memory_set_id=memory_set_id,
                observed_at="2026-12-10T22:00:00+09:00",
            ),
            _visual_record(
                visual_id="visual_observation:2",
                memory_set_id=memory_set_id,
                observed_at="2026-12-06T19:00:00+09:00",
            ),
        ],
        sensor_events=[],
    )

    now = "2026-12-22T20:51:00+09:00"
    # temporal_context 未指定時は従来の 3 キーを維持
    plain_time_context = service._build_time_context(current_time=now)
    assert set(plain_time_context.keys()) == {"current_time_text", "weekday", "part_of_day"}

    full_temporal = service._build_temporal_context(
        state=state,
        current_time=now,
        interaction_ref="interaction:direct:person:1",
        current_person_ref="person:1",
        include_person_context=True,
    )
    assert len(full_temporal["recent_runtime_sessions"]) == 3
    assert full_temporal["recent_runtime_sessions"][0]["status"] == "active"
    assert full_temporal["recent_runtime_sessions"][0]["since_previous_last_seen_label"] == "約8日"
    assert "gap_from_previous_label" not in full_temporal["recent_runtime_sessions"][0]
    assert full_temporal["recent_runtime_sessions"][1]["status"] == "interrupted"
    assert "last_seen_time_text" in full_temporal["recent_runtime_sessions"][1]
    assert "ended_time_text" not in full_temporal["recent_runtime_sessions"][1]
    assert full_temporal["recent_runtime_sessions"][2]["status"] == "ended"
    assert full_temporal["recent_runtime_sessions"][2]["ended_age_label"] == "12日前"

    assert len(full_temporal["recent_conversation_sessions"]) == 2
    assert full_temporal["recent_conversation_sessions"][0]["last_turn_age_label"] == "2分前"
    assert full_temporal["recent_conversation_sessions"][0]["gap_from_previous_label"] == "約12日"
    assert full_temporal["recent_conversation_sessions"][1]["last_turn_age_label"] == "12日前"
    assert full_temporal["recent_conversation_sessions"][1]["elapsed_since_last_turn_label"] == "約12日"

    assert full_temporal["recent_observation_dates"] == [
        "2026年12月10日（12日前）",
        "2026年12月6日（16日前）",
    ]

    # self_activity 隔離では人物側（会話区間・観測日付）を除外し、自分の稼働区間のみ残す
    isolated_temporal = service._build_temporal_context(
        state=state,
        current_time=now,
        interaction_ref="interaction:direct:person:1",
        current_person_ref="person:1",
        include_person_context=False,
    )
    assert set(isolated_temporal) == {"recent_runtime_sessions", "record_coverage"}
    assert isolated_temporal["record_coverage"] == {"runtime_sessions": "all_saved_records"}

    full_time_context = service._build_time_context(current_time=now, temporal_context=full_temporal)
    isolated_time_context = service._self_activity_time_context(full_time_context)
    assert isolated_time_context["temporal_context"] == isolated_temporal
    assert len(isolated_time_context["temporal_context"]["recent_runtime_sessions"]) == 3


def test_recall_pack_selection_and_prompts_include_time_context_and_age_labels(tmp_path: Path) -> None:
    service = OtomeKairoService(tmp_path)
    now = "2026-12-22T20:51:00+09:00"
    time_context = service._build_time_context(
        current_time=now,
        temporal_context={"recent_runtime_sessions": [], "recent_conversation_sessions": [], "recent_observation_dates": []},
    )
    persona = PersonaContext(
        display_name="Test",
        persona_prompt_text="テスト人格。",
        expression_addon=None,
        use_policy="テスト用。",
    )

    # 1. recall_pack_selection source_pack
    source_pack = service.recall._build_recall_pack_selection_source_pack(
        augmented_query_text="最後に話したのいつだっけ？",
        current_person_ref="person:1",
        recall_hint=service._empty_recall_hint(),
        candidate_sections={
            "person_model": [
                {
                    "source_kind": "memory_unit",
                    "memory_type": "fact",
                    "scope_type": "entity",
                    "scope_key": "person:1",
                    "subject_ref": "person:1",
                    "predicate": "works_on",
                    "object_ref_or_value": "coding",
                    "summary_text": "開発作業をしていた。",
                    "status": "confirmed",
                    "salience": 0.8,
                    "formed_at": "2026-12-10T21:00:00+09:00",
                    "last_confirmed_at": "2026-12-10T21:30:00+09:00",
                }
            ],
            "episodic_evidence": [
                {
                    "source_kind": "episode",
                    "primary_scope_type": "entity",
                    "primary_scope_key": "person:1",
                    "summary_text": "12月10日に会話した。",
                    "salience": 0.7,
                    "formed_at": "2026-12-10T21:31:22+09:00",
                    "open_loops": [],
                }
            ],
        },
        conflicts=[],
        persona_context=persona,
        current_time=now,
        time_context=time_context,
    )
    assert source_pack["time_context"] == time_context
    by_section = {s["section_name"]: s["candidates"] for s in source_pack["candidate_sections"]}
    assert by_section["person_model"][0]["age_label"] == "12日前"
    assert by_section["episodic_evidence"][0]["age_label"] == "12日前"

    # 2. input_interpretation messages
    messages = build_input_interpretation_messages(
        persona_context=persona,
        current_input=CurrentInput(
            sender_kind="person",
            sender_ref="person:1",
            source_kind="user_message",
            response_target_refs=("person:1",),
            interaction_context=None,
            text="久しぶり！",
        ),
        recent_turns=[],
        current_time=now,
        observations=None,
        time_context=time_context,
    )
    internal_payload = json.loads(messages[1]["content"].splitlines()[1])
    assert internal_payload["time_context"] == time_context
    assert "current_time_text" not in internal_payload

    # 3. _compact_recall_pack with current_time adds age_label
    compact = _compact_recall_pack(
        {
            "person_model": [
                {
                    "memory_type": "fact",
                    "scope_type": "entity",
                    "scope_key": "person:1",
                    "subject_ref": "person:1",
                    "predicate": "likes",
                    "object_ref_or_value": "coffee",
                    "summary_text": "コーヒーが好き。",
                    "status": "confirmed",
                    "formed_at": "2026-12-10T20:00:00+09:00",
                    "last_confirmed_at": "2026-12-10T20:00:00+09:00",
                }
            ],
            "episodic_evidence": [
                {
                    "primary_scope_type": "entity",
                    "primary_scope_key": "person:1",
                    "summary_text": "会話した。",
                    "formed_at": "2026-12-10T21:31:22+09:00",
                    "open_loops": [],
                }
            ],
            "event_evidence": [
                {
                    "kind": "conversation_input",
                    "role": "person",
                    "text": "またね。",
                    "created_at": "2026-12-10T21:31:22+09:00",
                }
            ],
            "visual_observations": [
                {
                    "observed_at": "2026-12-10T22:00:00+09:00",
                    "image_input_kind": "vision_capture_result",
                    "detailed_summary_text": "デスクトップ画面が見える。",
                }
            ],
        },
        current_time=now,
    )
    assert compact["person_model"][0]["age_label"] == "12日前"
    assert compact["episodic_evidence"][0]["age_label"] == "12日前"
    assert compact["event_evidence"][0]["age_label"] == "12日前"
    assert compact["visual_observations"][0]["age_label"] == "12日前"


def test_build_visual_observations_allocates_recent_and_important_slots_in_two_source_environment(
    tmp_path: Path,
) -> None:
    service = OtomeKairoService(tmp_path)
    memory_set_id = "memory_set:default"

    # 2 ソース（正面カメラ / デスクトップ）だけで、古い意味検索候補・重要候補・直近候補を作成
    queried_records = [
        _visual_record(
            visual_id=f"visual_observation:q{i}",
            memory_set_id=memory_set_id,
            observed_at=f"2026-12-06T19:{10 + i:02d}:00+09:00",
            source_kind="camera" if i % 2 == 0 else "desktop",
            vision_source_id="vision_source:cam" if i % 2 == 0 else "vision_source:desk",
            source_label="正面カメラ" if i % 2 == 0 else "デスクトップ",
            importance_score=0.4,
            duplicate_group_id=f"group:q{i}",
        )
        for i in range(8)
    ]
    important_records = [
        _visual_record(
            visual_id=f"visual_observation:imp{i}",
            memory_set_id=memory_set_id,
            observed_at=f"2026-12-08T18:{10 + i:02d}:00+09:00",
            source_kind="camera" if i % 2 == 0 else "desktop",
            vision_source_id="vision_source:cam" if i % 2 == 0 else "vision_source:desk",
            source_label="正面カメラ" if i % 2 == 0 else "デスクトップ",
            importance_score=0.85 - i * 0.01,
            duplicate_group_id=f"group:imp{i}",
        )
        for i in range(4)
    ]
    recent_records = [
        _visual_record(
            visual_id=f"visual_observation:rec{i}",
            memory_set_id=memory_set_id,
            observed_at=f"2026-12-10T22:{50 - i:02d}:00+09:00",
            source_kind="camera" if i % 2 == 0 else "desktop",
            vision_source_id="vision_source:cam" if i % 2 == 0 else "vision_source:desk",
            source_label="正面カメラ" if i % 2 == 0 else "デスクトップ",
            importance_score=0.4,
            duplicate_group_id=f"group:rec{i}",
        )
        for i in range(6)
    ]
    service.store.persist_observations(
        visual_records=queried_records + important_records + recent_records,
        sensor_events=[],
    )

    builder = RecallBuilder(store=service.store, llm=Mock())
    selected = builder._build_visual_observations(
        memory_set_id=memory_set_id,
        cycle_id="cycle:now",
        queried_records=queried_records,
        limit=8,
    )
    selected_ids = [item["visual_observation_id"] for item in selected]
    assert len(selected_ids) == 8
    # 意味検索 2 件（異ソース）+ 重要 1 件 + 直近 5 件（12/10 が確実に含まれる）
    assert selected_ids[:2] == ["visual_observation:q0", "visual_observation:q1"]
    assert selected_ids[2] == "visual_observation:imp0"
    assert selected_ids[3:] == [
        "visual_observation:rec0",
        "visual_observation:rec1",
        "visual_observation:rec2",
        "visual_observation:rec3",
        "visual_observation:rec4",
    ]


def test_age_and_date_formatters_handle_days_and_activity_compatibility() -> None:
    now = "2026-12-22T20:51:00+09:00"
    assert format_relative_age_label("2026-12-22T20:50:00+09:00", now) == "直前"
    assert format_relative_age_label("2026-12-22T20:21:00+09:00", now) == "30分前"
    assert format_relative_age_label("2026-12-22T01:51:00+09:00", now) == "19時間前"
    assert format_relative_age_label("2026-12-21T20:51:00+09:00", now) == "1日前"
    assert format_relative_age_label("2026-12-10T20:51:00+09:00", now) == "12日前"

    assert format_elapsed_duration_ja("2026-12-10T23:33:16+09:00", "2026-12-22T20:47:33+09:00") == "約12日"
    assert llm_local_date_label("2026-12-22", current_time=now) == "2026年12月22日（今日）"
    assert llm_local_date_label("2026-12-21", current_time=now) == "2026年12月21日（昨日）"
    assert llm_local_date_label("2026-12-10", current_time=now) == "2026年12月10日（12日前）"
    local = datetime(2026, 12, 10, 21, 31, 22).astimezone().isoformat()
    assert llm_local_datetime_label(local) == "2026年12月10日 木曜日 21時31分22秒"

    activity_mixin = ServiceInputActivityMixin()
    assert activity_mixin._activity_age_label("2026-12-10T20:51:00+09:00", current_time=now) == "12日前"
    assert activity_mixin._activity_age_label("2026-12-22T01:51:00+09:00", current_time=now) == "19時間前"


def test_conversation_cycle_propagates_temporal_context_end_to_end_and_touches_runtime_session(
    tmp_path: Path,
) -> None:
    service = OtomeKairoService(tmp_path)
    state = service.store.read_state()
    for model in state["model_presets"].values():
        model["model"] = "mock-test"
    for memory in state["memory_sets"].values():
        memory["embedding"].update(model="mock-embedding", embedding_dimension=3)
    service.store.write_state(state)
    memory_set_id = state["selected_memory_set_id"]
    token = service.acquire_console_access_token()["console_access_token"]

    # 過去の稼働セッション・会話・episode・視覚観測を用意
    old_session = service.store.start_runtime_session(started_at="2026-12-10T20:00:00+09:00")
    service.store.end_runtime_session(
        session_id=old_session["session_id"],
        ended_at="2026-12-10T23:33:16+09:00",
        end_reason="signal=SIGTERM",
    )
    old_event_id = _seed_turn_event(
        service,
        memory_set_id=memory_set_id,
        created_at="2026-12-10T21:31:22+09:00",
        role="person",
        kind="conversation_input",
        text="またね。",
    )
    episode_id = service.store.allocate_id("episode")
    episode_cycle_id = service.store.allocate_id("cycle")
    with service.store._memory_db() as conn:
        service.store._insert_episode(
            conn,
            {
                "episode_id": episode_id,
                "cycle_id": episode_cycle_id,
                "memory_set_id": memory_set_id,
                "episode_type": "conversation",
                "episode_series_id": None,
                "primary_scope_type": "entity",
                "primary_scope_key": "person:1",
                "summary_text": "12月10日に挨拶を交わした。",
                "outcome_text": None,
                "open_loops": [],
                "salience": 0.8,
                "formed_at": "2026-12-10T21:31:22+09:00",
                "linked_event_ids": [old_event_id],
            },
        )
    service.store.persist_observations(
        visual_records=[
            _visual_record(
                visual_id="visual_observation:e2e1",
                memory_set_id=memory_set_id,
                observed_at="2026-12-10T22:00:00+09:00",
            )
        ],
        sensor_events=[],
    )

    # 12 日後に起動し、46 秒後にユーザー発話が届く
    current_clock = ["2026-12-22T20:47:33+09:00"]
    service._now_iso = lambda: current_clock[0]
    active_session = service.begin_runtime_session()

    captured: dict[str, object] = {}
    llm_cls = type(service.llm)
    orig_interpret = llm_cls.generate_input_interpretation
    orig_select = llm_cls.generate_recall_pack_selection
    orig_decision = llm_cls.generate_decision

    def spy_interpret(self_llm, **kwargs):
        captured["interpret_time_context"] = kwargs.get("time_context")
        return orig_interpret(self_llm, **kwargs)

    def spy_select(self_llm, **kwargs):
        captured["selection_source_pack"] = kwargs.get("source_pack")
        return orig_select(self_llm, **kwargs)

    def spy_decision(self_llm, **kwargs):
        captured["decision_context"] = kwargs.get("context")
        return orig_decision(self_llm, **kwargs)

    current_clock[0] = "2026-12-22T20:48:19+09:00"
    with (
        patch.object(llm_cls, "generate_input_interpretation", spy_interpret),
        patch.object(llm_cls, "generate_recall_pack_selection", spy_select),
        patch.object(llm_cls, "generate_decision", spy_decision),
    ):
        response = service.handle_conversation(
            token,
            {
                "message_id": "chat_message:e2e-temporal",
                "text": "ただいま。しばらく間が空いちゃったね。",
                "interaction_context": {
                    "interaction_ref": "interaction:direct:person:1",
                    "speaker_ref": "person:1",
                    "participants": [{"person_ref": "person:1", "display_name": "マスター"}],
                },
            },
        )

    assert response["cycle_id"] is not None
    # 1) input_interpretation に時間軸文脈が渡っている
    interpret_tc = captured["interpret_time_context"]
    assert isinstance(interpret_tc, dict)
    assert len(interpret_tc["temporal_context"]["recent_runtime_sessions"]) == 2
    assert interpret_tc["temporal_context"]["recent_runtime_sessions"][0]["gap_from_previous_label"] == "約12日"
    assert len(interpret_tc["temporal_context"]["recent_conversation_sessions"]) == 1
    assert interpret_tc["temporal_context"]["recent_conversation_sessions"][0]["last_turn_age_label"] == "12日前"
    assert interpret_tc["temporal_context"]["recent_observation_dates"] == ["2026年12月10日（12日前）"]

    # 2) recall_pack_selection に time_context と候補 age_label が渡っている
    selection_pack = captured["selection_source_pack"]
    assert isinstance(selection_pack, dict)
    assert selection_pack["time_context"] == interpret_tc
    ep_section = next(s for s in selection_pack["candidate_sections"] if s["section_name"] == "episodic_evidence")
    assert ep_section["candidates"][0]["age_label"] == "12日前"

    # 3) decision_generation に time_context と current_time が渡っている
    decision_ctx = captured["decision_context"]
    assert decision_ctx.time_context == interpret_tc
    assert decision_ctx.current_time == "2026-12-22T20:48:19+09:00"

    # 4) cycle_trace に temporal_context が保存され、runtime_sessions.last_seen_at も更新されている
    trace = service.store.get_cycle_trace(response["cycle_id"])
    assert trace["decision_trace"]["internal_context_summary"]["time_context"] == interpret_tc
    latest_session = service.store.list_recent_runtime_sessions(limit=1)[0]
    assert latest_session["session_id"] == active_session["session_id"]
    assert latest_session["last_seen_at"] == "2026-12-22T20:48:19+09:00"


def test_self_activity_skips_visual_index_search_recent_records_and_digests(tmp_path):
    service = OtomeKairoService(tmp_path)
    state = service.store.read_state()
    memory_set_id = state["selected_memory_set_id"]
    state["memory_sets"][memory_set_id]["embedding"].update(model="mock-embedding", embedding_dimension=3)
    preset = state["model_presets"][state["selected_model_preset_id"]]
    preset["model"] = "mock-test"
    service.store.persist_observations(visual_records=[_visual_record(
        visual_id="visual_observation:1", memory_set_id=memory_set_id,
        observed_at="2026-12-10T22:00:00+09:00", source_kind="desktop",
        summary="画面に残る個人資料",
    )], sensor_events=[])
    current = CurrentInput("system", None, "background_thinking", (), None, "定期思考。")
    now = "2026-12-22T20:51:00+09:00"
    tc = service._build_cycle_time_context(state=state, current_time=now, current_input=current)
    pool = [{"source": "test", "factor_ref": "periodic_thought_topic:test", "kind": "periodic_thought_topic"}]
    with (
        patch.object(service.store, "list_visual_observation_vector_sources", side_effect=AssertionError),
        patch.object(service.store, "search_visual_observation_vectors", side_effect=AssertionError),
        patch.object(service.recall, "_build_visual_observations", side_effect=AssertionError),
        patch.object(service.recall, "_build_visual_daily_digests", side_effect=AssertionError),
        patch.object(service, "_build_agent_skill_context", return_value=None),
    ):
        materials = service._build_pipeline_skill_and_self_activity_materials(
            state=state, cycle_id="cycle:test", started_at=now, current_input=current,
            recent_turns=[], trigger_kind="background_thinking", observation_summary=None,
            capability_request_summary=None, due_periodic_thought_topics=[], ongoing_action_summary=None,
            capability_decision_view=[], initiative_context=None, workspace_context={"workspace_candidates": pool},
            model_config=preset, cycle_label="test", time_context=tc,
        )
    kwargs = dict(current_input=current, trigger_kind="background_thinking", current_time=now,
                  time_context=tc, affect_context={}, drive_state_summary=None, workspace_candidate_pool=pool)
    context = service._build_self_activity_decision_context(**kwargs, **materials)
    assert context.recall_pack["visual_observations"] == []
    assert context.recall_pack["visual_daily_digests"] == []
    assert "recent_observation_dates" not in context.time_context["temporal_context"]
    with pytest.raises(ValueError, match="requires isolated recall"):
        service._build_self_activity_decision_context(**kwargs, recall_pack={"visual_observations": [{}]})
    materials["self_activity_recall_pack"]["visual_daily_digests"] = [{"local_date": "2026-12-10"}]
    with pytest.raises(ValueError, match="cannot use visual recall"):
        service._build_self_activity_decision_context(**kwargs, **materials)


def test_calendar_day_difference_and_elapsed_duration_are_independent():
    previous = datetime(2026, 12, 10, 23, 51).astimezone().isoformat()
    clock = datetime(2026, 12, 12, 0, 1).astimezone()
    now = clock.isoformat()
    assert format_relative_age_label(previous, now) == "2日前"
    assert format_elapsed_duration_ja(previous, now) == "約1日"
    assert format_elapsed_duration_ja((clock - timedelta(seconds=60)).isoformat(), now) == "1分間"
    assert format_elapsed_duration_ja((clock - timedelta(seconds=59)).isoformat(), now) == "1分未満"


def test_interpretation_keeps_cycle_clock_across_midnight(tmp_path):
    service = OtomeKairoService(tmp_path)
    state = service.store.read_state()
    state["model_presets"][state["selected_model_preset_id"]]["model"] = "mock-test"
    clock = datetime(2026, 12, 22, 23, 59, 59).astimezone()
    started = clock.isoformat()
    observed = (clock + timedelta(seconds=2)).isoformat()
    current = CurrentInput("system", None, "wake", (), None, "確認。")
    tc = service._build_cycle_time_context(state=state, current_time=started, current_input=current)
    acquisition = service._new_observation_acquisition(state)
    try:
        with (
            patch.object(service, "_now_iso", return_value=observed),
            patch.object(type(service.llm), "generate_input_interpretation",
                         wraps=service.llm.generate_input_interpretation) as interpret,
        ):
            context, _ = service._interpret_observation_inputs(
                state=state, acquisition=acquisition, reference_time=started, time_context=tc,
                current_input=current, recent_turns=[], client_context={}, cycle_id=None,
            )
    finally:
        acquisition.close()
    assert context.snapshot.snapshot_at == observed
    call = interpret.call_args.kwargs
    assert call["current_time"] == started
    assert call["time_context"] is tc
    messages = build_input_interpretation_messages(**{
        key: value for key, value in call.items() if key not in {"model_config", "input_text"}
    })
    payload = json.loads(messages[1]["content"].splitlines()[1])
    assert "current_time_text" not in payload
    assert "23時59分59秒" in payload["time_context"]["current_time_text"]


def test_last_exchange_survives_one_sided_sessions_and_excludes_other_people(tmp_path):
    service = OtomeKairoService(tmp_path)
    state = service.store.read_state()
    mid = state["selected_memory_set_id"]
    interaction = "interaction:direct:person:1"
    state["model_presets"][state["selected_model_preset_id"]]["prompt_window"]["recent_turn_minutes"] = 30

    def turn(at, kind, person="person:1"):
        _seed_turn_event(
            service, memory_set_id=mid, created_at=at, interaction_ref=interaction,
            role="assistant" if kind == "speech" else "person", kind=kind,
            speaker_ref="self" if kind == "speech" else person, participant_refs=[person], text="発話",
        )

    turn("2026-12-10T20:00:00+09:00", "conversation_input")
    turn("2026-12-10T20:30:00+09:00", "speech")
    turn("2026-12-10T20:31:00+09:00", "speech")
    turn("2026-12-10T21:01:01+09:00", "conversation_input")
    for day in range(11, 17):
        turn(f"2026-12-{day}T20:00:00+09:00", "speech")
    turn("2026-12-16T20:01:00+09:00", "conversation_input", "person:2")
    turn("2026-12-16T20:02:00+09:00", "conversation_input")
    temporal = service._build_temporal_context(
        state=state, current_time="2026-12-16T20:02:00+09:00",
        interaction_ref=interaction, current_person_ref="person:1",
    )
    assert [s["participation"] for s in temporal["recent_conversation_sessions"]] == ["self_only"] * 5
    assert temporal["record_coverage"]["conversation_sessions"] == "older_records_omitted"
    assert temporal["latest_contact"] == {
        "person": llm_local_datetime_label("2026-12-10T21:01:01+09:00"),
        "self": llm_local_datetime_label("2026-12-16T20:00:00+09:00"),
        "exchange": llm_local_datetime_label("2026-12-10T20:30:00+09:00"),
    }


def test_record_coverage_only_marks_actual_truncation(tmp_path):
    service = OtomeKairoService(tmp_path)
    state = service.store.read_state()
    mid = state["selected_memory_set_id"]
    now = "2026-12-22T20:51:00+09:00"
    empty = service._build_temporal_context(state=state, current_time=now)
    assert empty["record_coverage"] == {
        "conversation_sessions": "no_target", "runtime_sessions": "no_saved_records",
        "observation_dates": "no_saved_records",
    }
    assert "latest_contact" not in empty
    for day in range(1, 6):
        service.store.start_runtime_session(started_at=f"2026-12-0{day}T20:00:00+09:00")
    records = [
        _visual_record(visual_id=f"visual_observation:{day}", memory_set_id=mid,
                       observed_at=f"2026-12-{day:02d}T20:00:00+09:00")
        for day in [*range(1, 8), 9, 23]
    ]
    records[-2]["retention_status"] = "excluded"
    service.store.persist_observations(visual_records=records, sensor_events=[])
    full = service._build_temporal_context(state=state, current_time=now, current_person_ref="person:1")
    assert full["record_coverage"] == {
        "conversation_sessions": "no_saved_records", "runtime_sessions": "all_saved_records",
        "observation_dates": "all_saved_records",
    }
    assert full["latest_contact"] == {}
    assert full["recent_observation_dates"][0].startswith("2026年12月7日")
    service.store.start_runtime_session(started_at="2026-12-06T20:00:00+09:00")
    service.store.persist_observations(visual_records=[_visual_record(
        visual_id="visual_observation:8", memory_set_id=mid, observed_at="2026-12-08T20:00:00+09:00",
    )], sensor_events=[])
    truncated = service._build_temporal_context(state=state, current_time=now)
    assert len(truncated["recent_runtime_sessions"]) == 5
    assert len(truncated["recent_observation_dates"]) == 7
    assert truncated["record_coverage"]["runtime_sessions"] == "older_records_omitted"
    assert truncated["record_coverage"]["observation_dates"] == "older_records_omitted"
    isolated = service._self_activity_time_context({"temporal_context": truncated})
    assert isolated["temporal_context"]["record_coverage"] == {"runtime_sessions": "older_records_omitted"}
