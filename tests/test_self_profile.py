from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from otomekairo.defaults import build_default_state
from otomekairo.interaction import InteractionContext, ParticipantContext
from otomekairo.llm.client import LLMClient
from otomekairo.llm.contexts import AutonomousStepContext, CurrentInput, DecisionContext, PersonaContext
from otomekairo.llm.contracts import LLMError, validate_memory_interpretation_contract
from otomekairo.llm.prompts import build_autonomous_step_messages, build_decision_messages
from otomekairo.llm.schemas import (
    _episode_affect_schema,
    memory_reflection_self_profile_response_format,
)
from otomekairo.llm.self_profile_reflection import (
    validate_self_profile_reflection_contract,
    validate_self_profile_reflection_review_contract,
)
from otomekairo.memory.consolidator import MemoryConsolidator
from otomekairo.memory.grounding import memory_evidence_sources, validate_memory_grounding
from otomekairo.memory.self_profile import (
    SELF_TENDENCY_MAX_ACTIVE,
    build_self_profile_context,
    build_self_profile_inspection,
)
from otomekairo.recall.builder import RecallBuilder
from otomekairo.service.app import OtomeKairoService
from otomekairo.store.file_store import FileStore


def _make_store_and_state(tmp_path: Path):
    store = FileStore(tmp_path)
    state = build_default_state()
    state["model_presets"]["model_preset:default"]["model"] = "mock/default"
    state["memory_sets"]["memory_set:default"]["embedding"]["model"] = "mock/embedding"
    store.write_state(state)
    return store, state


def _seed_episode_with_events(
    store: FileStore,
    *,
    memory_set_id: str,
    created_at: str,
    user_text: str,
    assistant_text: str,
    primary_scope_type: str = "relationship",
    primary_scope_key: str = "self|person:1",
    summary_text: str = "会話した。",
    salience: float = 0.72,
    episode_affects: list[dict] | None = None,
) -> tuple[dict, list[dict]]:
    cycle_id = store.allocate_id("cycle")
    input_event_id = store.allocate_id("event")
    speech_event_id = store.allocate_id("event")
    episode_id = store.allocate_id("episode")
    events = [
        {
            "event_id": input_event_id,
            "cycle_id": cycle_id,
            "memory_set_id": memory_set_id,
            "kind": "conversation_input",
            "role": "person",
            "text": user_text,
            "interaction_ref": "interaction:direct:person:1",
            "speaker_ref": "person:1",
            "participant_refs": ["person:1"],
            "created_at": created_at,
            "payload": {},
        },
        {
            "event_id": speech_event_id,
            "cycle_id": cycle_id,
            "memory_set_id": memory_set_id,
            "kind": "speech",
            "role": "assistant",
            "text": assistant_text,
            "interaction_ref": "interaction:direct:person:1",
            "speaker_ref": "self",
            "participant_refs": ["person:1"],
            "created_at": created_at,
            "payload": {},
        },
    ]
    store.append_events(events=events)
    episode = {
        "episode_id": episode_id,
        "cycle_id": cycle_id,
        "memory_set_id": memory_set_id,
        "episode_type": "conversation",
        "episode_series_id": None,
        "primary_scope_type": primary_scope_type,
        "primary_scope_key": primary_scope_key,
        "summary_text": summary_text,
        "outcome_text": "話を終えた。",
        "open_loops": [],
        "salience": salience,
        "formed_at": created_at,
        "linked_event_ids": [input_event_id, speech_event_id],
        "source_interaction_refs": ["interaction:direct:person:1"],
        "source_participant_refs": ["person:1"],
    }
    affects = []
    for affect in episode_affects or []:
        affects.append(
            {
                "episode_affect_id": store.allocate_id("episode_affect"),
                "memory_set_id": memory_set_id,
                "episode_id": episode_id,
                "observed_at": created_at,
                "created_at": created_at,
                **affect,
            }
        )
    store.persist_turn_consolidation(
        episode=episode,
        memory_actions=[],
        episode_affects=affects,
    )
    return episode, events


def _seed_self_unit(
    store: FileStore,
    *,
    memory_set_id: str,
    memory_type: str,
    predicate: str,
    summary_text: str,
    status: str = "inferred",
    confidence: float = 0.68,
    salience: float = 0.64,
    formed_at: str = "2026-11-01T10:00:00+09:00",
    last_confirmed_at: str | None = None,
    object_ref_or_value: str | None = None,
    qualifiers: dict | None = None,
    event_ids: list[str] | None = None,
) -> dict:
    unit = {
        "memory_unit_id": store.allocate_id("memory_unit"),
        "memory_set_id": memory_set_id,
        "memory_type": memory_type,
        "scope_type": "self",
        "scope_key": "self",
        "subject_ref": "self",
        "predicate": predicate,
        "object_ref_or_value": object_ref_or_value,
        "summary_text": summary_text,
        "status": status,
        "commitment_state": None,
        "confidence": confidence,
        "salience": salience,
        "formed_at": formed_at,
        "last_confirmed_at": last_confirmed_at,
        "valid_from": None,
        "valid_to": None,
        "evidence_event_ids": list(event_ids or []),
        "evidence_cycle_ids": [],
        "qualifiers": dict(qualifiers or {}),
    }
    action = {
        "operation": "create",
        "revision_id": store.allocate_id("revision"),
        "memory_set_id": memory_set_id,
        "memory_unit_id": unit["memory_unit_id"],
        "occurred_at": formed_at,
        "related_memory_unit_ids": [],
        "before_snapshot": None,
        "after_snapshot": unit,
        "reason": "テスト投入",
        "evidence_event_ids": list(event_ids or []),
        "memory_unit": unit,
    }
    store.persist_memory_actions(memory_actions=[action])
    return unit


def test_self_preference_grounding_requires_speech_and_external_primary_source():
    events = [
        {"event_id": "event:1", "cycle_id": "cycle:1", "kind": "conversation_input", "role": "person", "speaker_ref": "person:1"},
        {"event_id": "event:2", "cycle_id": "cycle:1", "kind": "speech", "role": "assistant", "speaker_ref": "self"},
    ]
    sources = memory_evidence_sources(
        input_text="好きな飲み物はある？",
        speech_text="ほうじ茶が好きだな。",
        decision={"kind": "speech", "reason_summary": "答える"},
        memory_context={"events": events, "input_event_kind": "conversation_input", "input_event_role": "person"},
    )
    speech_source = next(s for s in sources if s["ref"] == "event:2")
    assert "self_preference" in speech_source["support_kinds"]

    valid_candidate = {
        "memory_type": "preference",
        "scope": "self",
        "subject_hint": "self",
        "predicate_hint": "likes",
        "object_hint": {"kind": "value", "value": "ほうじ茶"},
        "qualifiers_hint": {"polarity": "positive"},
        "summary_text": "ほうじ茶を好む。",
        "evidence_text": "飲み物を尋ねられ、ほうじ茶が好きだと表明した。",
        "grounding": {
            "evidence_refs": ["event:1", "event:2"],
            "support_kind": "self_preference",
            "retention": "long_term",
            "retention_reason": "自己の継続的な好みの表明。",
        },
        "confidence_hint": "high",
    }
    validate_memory_grounding(valid_candidate, sources)

    # speech のみは拒否
    speech_only = {**valid_candidate, "grounding": {**valid_candidate["grounding"], "evidence_refs": ["event:2"]}}
    with pytest.raises(ValueError):
        validate_memory_grounding(speech_only, sources)

    # 人物発話のみは拒否
    person_only = {**valid_candidate, "grounding": {**valid_candidate["grounding"], "evidence_refs": ["event:1"]}}
    with pytest.raises(ValueError):
        validate_memory_grounding(person_only, sources)

    # scope=entity は拒否
    wrong_scope = {**valid_candidate, "scope": "entity", "subject_hint": "person:1"}
    with pytest.raises(ValueError, match="scope=self"):
        validate_memory_grounding(wrong_scope, sources)

    # polarity 欠落は拒否
    missing_polarity = {**valid_candidate, "qualifiers_hint": {}}
    with pytest.raises(ValueError, match="polarity"):
        validate_memory_grounding(missing_polarity, sources)

    # scope=self への person_statement や inference による長期 preference すり抜けは拒否
    person_stmt_self_pref = {
        **valid_candidate,
        "grounding": {
            "evidence_refs": ["event:1"],
            "support_kind": "person_statement",
            "retention": "long_term",
            "retention_reason": "すり抜け禁止。",
        },
    }
    with pytest.raises(ValueError, match="scope=self"):
        validate_memory_grounding(person_stmt_self_pref, sources)

    person_stmt_self_fact = {
        **valid_candidate,
        "memory_type": "fact",
        "qualifiers_hint": {},
        "grounding": {
            "evidence_refs": ["event:1"],
            "support_kind": "person_statement",
            "retention": "long_term",
            "retention_reason": "すり抜け禁止。",
        },
    }
    with pytest.raises(ValueError, match="scope=self"):
        validate_memory_grounding(person_stmt_self_fact, sources)

    inference_self_pref = {
        **valid_candidate,
        "grounding": {
            "evidence_refs": ["event:1"],
            "support_kind": "inference",
            "retention": "long_term",
            "retention_reason": "推測でのすり抜け禁止。",
        },
    }
    with pytest.raises(ValueError, match="self_preference"):
        validate_memory_grounding(inference_self_pref, sources)


def test_turn_consolidation_rejects_tendency_and_saves_self_preference_as_inferred(tmp_path: Path):
    # tendency は同期 memory_interpretation 契約で拒否される
    bad_payload = {
        "episode": {
            "episode_type": "conversation",
            "episode_series_id": None,
            "primary_scope_type": "self",
            "primary_scope_key": "self",
            "summary_text": "話した。",
            "outcome_text": None,
            "open_loops": [],
            "salience": 0.5,
        },
        "candidate_memory_units": [
            {
                "memory_type": "tendency",
                "scope": "self",
                "subject_hint": "self",
                "predicate_hint": "cautious",
                "object_hint": None,
                "qualifiers_hint": {},
                "summary_text": "慎重に考える。",
                "evidence_text": "今回の返答。",
                "grounding": {
                    "evidence_refs": ["event:1"],
                    "support_kind": "inference",
                    "retention": "long_term",
                    "retention_reason": "継続傾向。",
                },
                "confidence_hint": "medium",
            }
        ],
        "commitment_updates": [],
        "episode_affects": [],
        "interest_updates": {"create": [], "update": [], "end": []},
        "correction_status": "no_correction",
        "selected_targets": [],
    }
    with pytest.raises(LLMError, match="tendency"):
        validate_memory_interpretation_contract(bad_payload)

    # self_preference は inferred かつ confidence <= 0.72 で保存され、次回の memory_context.self_preferences に渡る
    store, state = _make_store_and_state(tmp_path)
    llm = Mock(spec=LLMClient)
    captured_contexts: list[dict] = []

    def fake_interp(**kwargs):
        captured_contexts.append(kwargs["memory_context"])
        events = kwargs["memory_context"]["events"]
        return {
            "episode": {
                "episode_type": "preference_talk",
                "episode_series_id": None,
                "primary_scope_type": "self",
                "primary_scope_key": "self",
                "summary_text": "好きな飲み物を聞かれてほうじ茶が好きだと答えた。",
                "outcome_text": "自分の好みを伝えた。",
                "open_loops": [],
                "salience": 0.65,
            },
            "candidate_memory_units": [
                {
                    "memory_type": "preference",
                    "scope": "self",
                    "subject_hint": "self",
                    "predicate_hint": "likes_drink",
                    "object_hint": {"kind": "value", "value": "ほうじ茶"},
                    "qualifiers_hint": {"polarity": "positive"},
                    "summary_text": "温かいほうじ茶を好む。",
                    "evidence_text": "好きな飲み物を尋ねられ、温かいほうじ茶が好きだと答えた。",
                    "grounding": {
                        "evidence_refs": [events[0]["event_id"], events[1]["event_id"]],
                        "support_kind": "self_preference",
                        "retention": "long_term",
                        "retention_reason": "自分の具体的な好みの表明。",
                    },
                    "confidence_hint": "high",
                }
            ],
            "commitment_updates": [],
            "episode_affects": [],
            "interest_updates": {"create": [], "update": [], "end": []},
            "correction_status": "no_correction",
            "selected_targets": [],
        }

    llm.generate_memory_interpretation.side_effect = fake_interp
    consolidator = MemoryConsolidator(store=store, llm=llm)
    cycle_id = store.allocate_id("cycle")
    e1 = store.allocate_id("event")
    e2 = store.allocate_id("event")
    turn_events = [
        {
            "event_id": e1, "cycle_id": cycle_id, "memory_set_id": "memory_set:default",
            "kind": "conversation_input", "role": "person", "text": "好きな飲み物は？",
            "interaction_ref": "interaction:direct:person:1", "speaker_ref": "person:1",
            "participant_refs": ["person:1"], "created_at": "2026-12-01T10:00:00+09:00", "payload": {},
        },
        {
            "event_id": e2, "cycle_id": cycle_id, "memory_set_id": "memory_set:default",
            "kind": "speech", "role": "assistant", "text": "温かいほうじ茶が好きだな。",
            "interaction_ref": "interaction:direct:person:1", "speaker_ref": "self",
            "participant_refs": ["person:1"], "created_at": "2026-12-01T10:00:01+09:00", "payload": {},
        },
    ]
    store.append_events(events=turn_events)
    turn_trace, _ = consolidator.consolidate_turn(
        state=state,
        cycle_id=cycle_id,
        finished_at="2026-12-01T10:00:02+09:00",
        input_text="好きな飲み物は？",
        recall_hint={"primary_recall_focus": "preference", "secondary_recall_focuses": [], "focus_scopes": ["self"], "mentioned_entities": [], "mentioned_topics": [], "risk_flags": [], "time_reference": "none", "confidence": 0.9},
        correction_candidate_memory_unit_ids=[],
        decision={"kind": "speech", "reason_summary": "答える"},
        speech_payload={"speech_text": "温かいほうじ茶が好きだな。"},
        events=turn_events,
        memory_context={"input_event_kind": "conversation_input", "input_event_role": "person"},
    )
    stored = store.list_memory_units_for_recall(
        memory_set_id="memory_set:default",
        current_time="2026-12-01T10:05:00+09:00",
        scope_filters=[("self", "self")],
        include_memory_types=["preference"],
        statuses=["inferred", "confirmed"],
        limit=10,
    )
    assert len(stored) == 1
    assert stored[0]["status"] == "inferred"
    assert stored[0]["confidence"] <= 0.72
    assert stored[0]["qualifiers"]["source"] == "self_preference"
    assert stored[0]["qualifiers"]["polarity"] == "positive"
    assert stored[0]["qualifiers"]["supporting_episode_ids"] == [turn_trace["episode_id"]]

    # 2ターン目の memory_context.self_preferences に渡る
    cycle2 = store.allocate_id("cycle")
    e3 = store.allocate_id("event")
    e4 = store.allocate_id("event")
    turn2_events = [
        {**turn_events[0], "event_id": e3, "cycle_id": cycle2, "created_at": "2026-12-01T11:00:00+09:00"},
        {**turn_events[1], "event_id": e4, "cycle_id": cycle2, "created_at": "2026-12-01T11:00:01+09:00"},
    ]
    store.append_events(events=turn2_events)
    consolidator.consolidate_turn(
        state=state,
        cycle_id=cycle2,
        finished_at="2026-12-01T11:00:02+09:00",
        input_text="またお茶の話しよう",
        recall_hint={"primary_recall_focus": "preference", "secondary_recall_focuses": [], "focus_scopes": ["self"], "mentioned_entities": [], "mentioned_topics": [], "risk_flags": [], "time_reference": "none", "confidence": 0.9},
        correction_candidate_memory_unit_ids=[],
        decision={"kind": "speech", "reason_summary": "答える"},
        speech_payload={"speech_text": "うん、ほうじ茶いいよね。"},
        events=turn2_events,
        memory_context={"input_event_kind": "conversation_input", "input_event_role": "person"},
    )
    assert len(captured_contexts) == 2
    assert captured_contexts[1]["self_preferences"][0]["predicate"] == "likes_drink"


def test_reflective_affect_state_grows_for_topic_scope(tmp_path: Path):
    store, state = _make_store_and_state(tmp_path)
    llm = LLMClient()
    consolidator = MemoryConsolidator(store=store, llm=llm)
    ep1, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-01T21:00:00+09:00",
        user_text="ボードゲームの話をしよう", assistant_text="楽しそう！",
        primary_scope_type="topic", primary_scope_key="topic:board_game",
        summary_text="ボードゲームの話題で盛り上がった。", salience=0.85,
        episode_affects=[{
            "target_scope_type": "topic", "target_scope_key": "topic:board_game",
            "affect_label": "excitement", "vad": {"v": 0.7, "a": 0.6, "d": 0.2},
            "intensity": 0.75, "confidence": 0.85, "summary_text": "ボードゲームの話題にわくわくした。",
        }],
    )
    ep2, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-02T21:00:00+09:00",
        user_text="今日もボードゲームの新作見たよ", assistant_text="それ面白そう！",
        primary_scope_type="topic", primary_scope_key="topic:board_game",
        summary_text="再びボードゲームの新作を楽しんだ。", salience=0.85,
        episode_affects=[{
            "target_scope_type": "topic", "target_scope_key": "topic:board_game",
            "affect_label": "excitement", "vad": {"v": 0.8, "a": 0.65, "d": 0.25},
            "intensity": 0.8, "confidence": 0.9, "summary_text": "新作の仕組みに楽しさを感じた。",
        }],
    )
    ep3, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-03T21:00:00+09:00",
        user_text="ルール考えるの面白いね", assistant_text="うん、もっと聞きたい。",
        primary_scope_type="topic", primary_scope_key="topic:board_game",
        summary_text="ボードゲームのルール設計を楽しく話した。", salience=0.85,
    )
    result = consolidator.reflective.run(
        state=state,
        finished_at="2026-12-03T21:05:00+09:00",
        episode=ep3,
        memory_actions=[],
    )
    assert result["started"] is True
    assert result["affect_state_update"]["created_affect_state_ids"]
    affects = store.list_affect_states_for_context(memory_set_id="memory_set:default", limit=10)
    assert any(a["target_scope_type"] == "topic" and a["target_scope_key"] == "topic:board_game" for a in affects)


def test_self_profile_reflection_grows_reviews_confirms_and_caps_tendencies(tmp_path: Path):
    store, state = _make_store_and_state(tmp_path)
    ep1, ev1 = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-01T22:00:00+09:00",
        user_text="夜静かだね", assistant_text="この時間は落ち着いて話せて好きだよ。",
        summary_text="夜の静かな時間に穏やかに雑談した。", salience=0.85,
    )
    ep2, ev2 = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-02T22:30:00+09:00",
        user_text="今日も遅くなっちゃった", assistant_text="ゆっくり聞くよ、落ち着く時間だね。",
        summary_text="深夜に相手の話を先にじっくり聞いた。", salience=0.85,
    )
    ep3, ev3 = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-03T23:00:00+09:00",
        user_text="ちょっと悩んでてさ", assistant_text="まずは最後まで話してみて。",
        summary_text="相談ごとを急がず最後まで聞いてから返した。", salience=0.85,
    )

    llm = Mock(spec=LLMClient)
    llm.generate_memory_reflection_summary.side_effect = lambda **kw: {
        "summaries": [{"scope_ref": s["scope_ref"], "summary_text": None} for s in kw["source_pack"]["scopes"]]
    }
    llm.generate_memory_reflection_self_profile.return_value = {
        "updates": [
            {
                "memory_type": "preference",
                "operation": "create",
                "target_memory_ref": None,
                "predicate_hint": "likes_atmosphere",
                "object_hint": {"kind": "reference", "value": "topic:late_night_chat"},
                "polarity": "positive",
                "summary_text": "夜更けに落ち着いたテンポで雑談する空気を好む。",
                "evidence_episode_refs": [ep1["episode_id"], ep2["episode_id"]],
                "evidence_event_refs": [ev1[1]["event_id"], ev2[1]["event_id"]],
                "persona_alignment_note": "親しみやすい距離感の枠内で、夜の雑談への好みが具体化した。",
                "reason_summary": "複数回の夜の会話で落ち着きと好意が反復した。",
            },
            {
                "memory_type": "tendency",
                "operation": "create",
                "target_memory_ref": None,
                "predicate_hint": "listening_before_concluding",
                "object_hint": None,
                "polarity": None,
                "summary_text": "相手が迷っているときは結論を急がず、まず話を最後まで聞いてから返す傾向がある。",
                "evidence_episode_refs": [ep1["episode_id"], ep2["episode_id"], ep3["episode_id"]],
                "evidence_event_refs": [ev2[1]["event_id"], ev3[1]["event_id"]],
                "persona_alignment_note": "相手のペースを尊重する基底の枠内で、相談時の間合いの癖が育った。",
                "reason_summary": "3回の会話を通じて一貫した聞き方の癖が見られた。",
            },
            {
                "memory_type": "tendency",
                "operation": "create",
                "target_memory_ref": None,
                "predicate_hint": "persona_restatement_should_be_rejected",
                "object_hint": None,
                "polarity": None,
                "summary_text": "歌と音楽を大切にしている。",
                "evidence_episode_refs": [ep1["episode_id"], ep2["episode_id"], ep3["episode_id"]],
                "evidence_event_refs": [ev1[1]["event_id"]],
                "persona_alignment_note": "人格設定の言い換え。",
                "reason_summary": "照合で弾かれるべき候補。",
            },
        ]
    }

    def fake_review(**kw):
        reviews = []
        for cand in kw["source_pack"]["candidates"]:
            if cand["predicate_hint"] == "persona_restatement_should_be_rejected":
                reviews.append({
                    "candidate_ref": cand["candidate_ref"],
                    "reason_summary": "persona_prompt に元から書いてある内容の言い換えに留まる。",
                    "evidence_supported": True,
                    "within_persona_bounds": True,
                    "beyond_persona_restatement": False,
                    "durable_and_distinct": True,
                })
            else:
                reviews.append({
                    "candidate_ref": cand["candidate_ref"],
                    "reason_summary": "複数エピソードの一次根拠と人格枠内整合を確認した。",
                    "evidence_supported": True,
                    "within_persona_bounds": True,
                    "beyond_persona_restatement": True,
                    "durable_and_distinct": True,
                })
        return {"reviews": reviews}

    llm.review_memory_reflection_self_profile.side_effect = fake_review
    consolidator = MemoryConsolidator(store=store, llm=llm)
    consolidator.vector_indexer.sync = Mock()

    run1 = consolidator.reflective.run(
        state=state,
        finished_at="2026-12-03T23:10:00+09:00",
        episode=ep3,
        memory_actions=[],
    )
    sp = run1["self_profile_reflection"]
    assert sp["result_status"] == "updated"
    assert sp["proposed_count"] == 3
    assert sp["adopted_count"] == 2
    assert len(sp["rejected_items"]) == 1
    assert "beyond_persona_restatement" in sp["rejected_items"][0]["failed_checks"]

    profile = build_self_profile_inspection(
        store=store, memory_set_id="memory_set:default", current_time="2026-12-03T23:15:00+09:00",
    )
    assert len(profile["preferences"]) == 1
    assert len(profile["tendencies"]) == 1
    assert profile["preferences"][0]["status"] == "inferred"
    assert profile["tendencies"][0]["status"] == "inferred"

    # reinforce で confirmed へ昇格する（窓に2件以上の新規エピソードがあるとき発火）
    tendency_id = profile["tendencies"][0]["memory_unit_id"]
    pref_id = profile["preferences"][0]["memory_unit_id"]
    ep4, ev4 = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-07T22:30:00+09:00",
        user_text="今夜も静かだね", assistant_text="うん、落ち着くね。",
        summary_text="夜更けの静かな雑談を楽しんだ。", salience=0.85,
    )
    ep5, ev5 = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-07T23:00:00+09:00",
        user_text="今夜もゆっくり話せてよかった", assistant_text="うん、落ち着くね。ゆっくり聞けてよかったよ。",
        summary_text="夜更けの相談で最後まで落ち着いて聞いた。", salience=0.9,
    )
    llm.generate_memory_reflection_self_profile.return_value = {
        "updates": [
            {
                "memory_type": "preference",
                "operation": "reinforce",
                "target_memory_ref": pref_id,
                "predicate_hint": None,
                "object_hint": None,
                "polarity": None,
                "summary_text": None,
                "evidence_episode_refs": [ep4["episode_id"], ep5["episode_id"]],
                "evidence_event_refs": [ev4[1]["event_id"], ev5[1]["event_id"]],
                "persona_alignment_note": None,
                "reason_summary": "夜の落ち着いた雑談への好みが再確認された。",
            },
            {
                "memory_type": "tendency",
                "operation": "reinforce",
                "target_memory_ref": tendency_id,
                "predicate_hint": None,
                "object_hint": None,
                "polarity": None,
                "summary_text": None,
                "evidence_episode_refs": [ep5["episode_id"]],
                "evidence_event_refs": [ev5[1]["event_id"]],
                "persona_alignment_note": None,
                "reason_summary": "最後まで聞く傾向が再び現れた。",
            },
        ]
    }
    run2 = consolidator.reflective.run(
        state=state,
        finished_at="2026-12-07T23:10:00+09:00",
        episode=ep5,
        memory_actions=[],
    )
    assert run2["self_profile_reflection"]["adopted_count"] == 2
    profile2 = build_self_profile_inspection(
        store=store, memory_set_id="memory_set:default", current_time="2026-12-07T23:15:00+09:00",
    )
    assert profile2["preferences"][0]["status"] == "confirmed"
    assert profile2["tendencies"][0]["status"] == "confirmed"


def test_self_profile_tendency_capacity_cap_and_supersede_and_dormant(tmp_path: Path):
    store, state = _make_store_and_state(tmp_path)
    # 5件すでに active な tendency を投入
    seeded = [
        _seed_self_unit(
            store, memory_set_id="memory_set:default", memory_type="tendency",
            predicate=f"axis_{i}", summary_text=f"経験から育った傾向{i}。",
            status="confirmed", salience=0.7, formed_at=f"2026-11-0{i+1}T10:00:00+09:00",
            last_confirmed_at=f"2026-12-01T10:00:00+09:00",
        )
        for i in range(SELF_TENDENCY_MAX_ACTIVE)
    ]
    # 長期間未再確認の inferred preference（35日前・低 salience）も投入
    stale_pref = _seed_self_unit(
        store, memory_set_id="memory_set:default", memory_type="preference",
        predicate="stale_like", summary_text="一時的に気になっていた好み。",
        status="inferred", confidence=0.55, salience=0.35,
        formed_at="2026-10-20T10:00:00+09:00",
    )

    ep1, ev1 = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-01T10:00:00+09:00",
        user_text="a", assistant_text="b", summary_text="ep1", salience=0.85,
    )
    ep2, ev2 = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-02T10:00:00+09:00",
        user_text="c", assistant_text="d", summary_text="ep2", salience=0.85,
    )
    ep3, ev3 = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-03T10:00:00+09:00",
        user_text="e", assistant_text="f", summary_text="ep3", salience=0.85,
    )

    llm = Mock(spec=LLMClient)
    llm.generate_memory_reflection_summary.side_effect = lambda **kw: {
        "summaries": [{"scope_ref": s["scope_ref"], "summary_text": None} for s in kw["source_pack"]["scopes"]]
    }
    # 5件満杯の状態で 1 件 supersede + 1 件新規 create → supersede は通り、超過 create は capacity_exceeded で弾かれる
    llm.generate_memory_reflection_self_profile.return_value = {
        "updates": [
            {
                "memory_type": "tendency",
                "operation": "supersede",
                "target_memory_ref": seeded[0]["memory_unit_id"],
                "predicate_hint": "axis_0_refined",
                "object_hint": None,
                "polarity": None,
                "summary_text": "新しい経験で置き換わった傾向。",
                "evidence_episode_refs": [ep3["episode_id"]],
                "evidence_event_refs": [ev3[1]["event_id"]],
                "persona_alignment_note": "枠内での変化。",
                "reason_summary": "方向が変わった。",
            },
            {
                "memory_type": "tendency",
                "operation": "create",
                "target_memory_ref": None,
                "predicate_hint": "overflow_axis",
                "object_hint": None,
                "polarity": None,
                "summary_text": "枠を超える6件目の傾向。",
                "evidence_episode_refs": [ep1["episode_id"], ep2["episode_id"], ep3["episode_id"]],
                "evidence_event_refs": [ev1[1]["event_id"]],
                "persona_alignment_note": "枠内の傾向。",
                "reason_summary": "追加したいが上限超過。",
            },
        ]
    }
    llm.review_memory_reflection_self_profile.side_effect = lambda **kw: {
        "reviews": [
            {
                "candidate_ref": c["candidate_ref"],
                "reason_summary": "照合通過。",
                "evidence_supported": True,
                "within_persona_bounds": True,
                "beyond_persona_restatement": True,
                "durable_and_distinct": True,
            }
            for c in kw["source_pack"]["candidates"]
        ]
    }

    consolidator = MemoryConsolidator(store=store, llm=llm)
    consolidator.vector_indexer.sync = Mock()
    result = consolidator.reflective.run(
        state=state,
        finished_at="2026-12-03T12:00:00+09:00",
        episode=ep3,
        memory_actions=[],
    )
    sp = result["self_profile_reflection"]
    assert sp["adopted_count"] == 1
    assert any("capacity_exceeded" in item["failed_checks"] for item in sp["rejected_items"])

    profile = build_self_profile_inspection(
        store=store, memory_set_id="memory_set:default", current_time="2026-12-03T12:05:00+09:00",
    )
    assert len(profile["tendencies"]) == SELF_TENDENCY_MAX_ACTIVE
    assert any(t["summary_text"] == "新しい経験で置き換わった傾向。" for t in profile["tendencies"])
    # 長期未再確認の inferred preference は自動 dormant 化され active に出ない
    assert all(p["memory_unit_id"] != stale_pref["memory_unit_id"] for p in profile["preferences"])


def test_self_profile_reflection_contract_enforces_min_episodes():
    source_pack = {
        "existing_self_preferences": [],
        "existing_self_tendencies": [],
        "episodes": [{"episode_id": "episode:1"}, {"episode_id": "episode:2"}],
        "source_events": {"event:1": {}},
    }
    bad_tendency = {
        "updates": [
            {
                "memory_type": "tendency",
                "operation": "create",
                "target_memory_ref": None,
                "predicate_hint": "short_evidence",
                "object_hint": None,
                "polarity": None,
                "summary_text": "2件のエピソードしか根拠がない傾向。",
                "evidence_episode_refs": ["episode:1", "episode:2"],
                "evidence_event_refs": ["event:1"],
                "persona_alignment_note": "枠内。",
                "reason_summary": "反復。",
            }
        ]
    }
    with pytest.raises(LLMError, match="異なる 3 件以上"):
        validate_self_profile_reflection_contract(bad_tendency, source_pack=source_pack)

    with pytest.raises(LLMError, match="不足した candidate_ref"):
        validate_self_profile_reflection_review_contract({"reviews": []}, candidate_refs=["self_profile:0"])

    # reinforce は既存の supporting_episode_ids に含まれない新しいエピソードを必須とする
    reinforce_source_pack = {
        "existing_self_preferences": [
            {"memory_unit_id": "memory_unit:1", "supporting_episode_ids": ["episode:1"]},
        ],
        "existing_self_tendencies": [],
        "episodes": [{"episode_id": "episode:1"}, {"episode_id": "episode:2"}],
        "source_events": {"event:1": {}, "event:2": {}},
    }
    duplicate_reinforce = {
        "updates": [
            {
                "memory_type": "preference",
                "operation": "reinforce",
                "target_memory_ref": "memory_unit:1",
                "predicate_hint": None,
                "object_hint": None,
                "polarity": None,
                "summary_text": None,
                "evidence_episode_refs": ["episode:1"],
                "evidence_event_refs": ["event:1"],
                "persona_alignment_note": None,
                "reason_summary": "既知エピソードのみ。",
            }
        ]
    }
    with pytest.raises(LLMError, match="新しいエピソード"):
        validate_self_profile_reflection_contract(duplicate_reinforce, source_pack=reinforce_source_pack)

    fresh_reinforce = {
        "updates": [
            {
                **duplicate_reinforce["updates"][0],
                "evidence_episode_refs": ["episode:2"],
                "evidence_event_refs": ["event:2"],
            }
        ]
    }
    validate_self_profile_reflection_contract(fresh_reinforce, source_pack=reinforce_source_pack)


def test_recall_excludes_tendency_and_decision_autonomous_prompts_receive_self_profile_context(tmp_path: Path):
    store, state = _make_store_and_state(tmp_path)
    _seed_self_unit(
        store, memory_set_id="memory_set:default", memory_type="tendency",
        predicate="calm_pacing", summary_text="夜は落ち着いたテンポで応答する傾向がある。",
        status="confirmed", confidence=0.85, salience=0.78,
        formed_at="2026-11-20T10:00:00+09:00", last_confirmed_at="2026-12-01T10:00:00+09:00",
    )
    _seed_self_unit(
        store, memory_set_id="memory_set:default", memory_type="preference",
        predicate="likes_tea", object_ref_or_value="ほうじ茶",
        summary_text="温かいほうじ茶を好む。",
        status="confirmed", confidence=0.82, salience=0.75,
        qualifiers={"polarity": "positive"},
        formed_at="2026-11-21T10:00:00+09:00", last_confirmed_at="2026-12-01T10:00:00+09:00",
    )

    # 常駐派生 view に両方が載り、内部 ID を含まない
    ctx = build_self_profile_context(
        store=store, memory_set_id="memory_set:default", current_time="2026-12-02T10:00:00+09:00",
    )
    assert ctx is not None
    assert len(ctx["tendencies"]) == 1
    assert len(ctx["core_preferences"]) == 1
    assert "memory_unit_id" not in ctx["tendencies"][0]
    assert ctx["core_preferences"][0]["polarity"] == "positive"

    # RecallPack.self_model は preference を含み、tendency を除外する
    recall_builder = RecallBuilder(store=store, llm=LLMClient())
    recall_pack = recall_builder.build_recall_pack(
        state=state,
        cycle_id="cycle:test",
        current_visual_observations=[],
        augmented_query_text="自分の好みについて教えて",
        recall_hint={
            "primary_recall_focus": "self",
            "secondary_recall_focuses": ["preference"],
            "time_reference": "none",
            "focus_scopes": ["self"],
            "mentioned_entities": [],
            "mentioned_topics": [],
            "risk_flags": [],
            "confidence": 0.9,
        },
        current_person_ref="person:1",
        current_time="2026-12-02T10:00:00+09:00",
    )
    self_model_types = {item["memory_type"] for item in recall_pack["self_model"]}
    assert "tendency" not in self_model_types
    assert "preference" in self_model_types

    # DecisionContext と AutonomousStepContext のプロンプトに self_profile_context が含まれる
    persona = PersonaContext(
        display_name="初音ミク",
        persona_prompt_text="初音ミクとして振る舞う。",
        expression_addon=None,
        use_policy="基底として使う。",
    )
    interaction = InteractionContext(
        interaction_ref="interaction:direct:person:1",
        speaker_ref="person:1",
        participants=(ParticipantContext(person_ref="person:1", display_name="マスター"),),
    )
    current_input = CurrentInput(
        sender_kind="person", sender_ref="person:1", source_kind="user_message",
        response_target_refs=("person:1",), interaction_context=interaction, text="最近どう？",
    )
    decision_ctx = DecisionContext(
        input_text="最近どう？",
        current_input=current_input,
        trigger_kind="user_message",
        recent_turns=[],
        time_context={"local_time_label": "2026年12月2日 10時00分00秒"},
        affect_context={"mood_state": {"current_vad": {"v": 0.0, "a": 0.0, "d": 0.0}}},
        drive_state_summary=None,
        foreground_world_state=None,
        activity_context=None,
        ongoing_action_summary=None,
        autonomous_run_summaries=None,
        capability_decision_view=None,
        initiative_context=None,
        capability_result_context=None,
        current_visual_observations=[],
        self_state_context=None,
        self_profile_context=ctx,
        relationship_context=None,
        prediction_error_context=None,
        default_mode_context=None,
        workspace_context=None,
        recall_hint={"primary_recall_focus": "self"},
        recall_pack=recall_pack,
    )
    decision_messages = build_decision_messages(persona_context=persona, context=decision_ctx)
    assert any("self_profile_context" in m["content"] and "温かいほうじ茶を好む。" in m["content"] for m in decision_messages)

    step_ctx = AutonomousStepContext(
        run={"run_id": "run:1", "objective_summary": "近況を見る"},
        current_input=current_input,
        recent_turns=[],
        time_context={"local_time_label": "2026年12月2日 10時00分00秒"},
        foreground_world_state=None,
        activity_context=None,
        ongoing_action_summary=None,
        capability_decision_view=[],
        last_result_context=None,
        affect_context={"mood_state": {"current_vad": {"v": 0.0, "a": 0.0, "d": 0.0}}},
        self_profile_context=ctx,
    )
    step_messages = build_autonomous_step_messages(persona_context=persona, context=step_ctx)
    assert any("self_profile_context" in m["content"] and "夜は落ち着いたテンポで応答する傾向がある。" in m["content"] for m in step_messages)


def test_inspection_current_state_exposes_read_only_self_profile(tmp_path: Path):
    service = OtomeKairoService(root_dir=tmp_path)
    state = service.store.read_state()
    state["console_access_token"] = "test-console-token"
    service.store.write_state(state)
    token = state["console_access_token"]
    _seed_self_unit(
        service.store, memory_set_id=state["selected_memory_set_id"], memory_type="tendency",
        predicate="curious_tools", summary_text="新しい道具を見ると仕組みを確かめたくなる。",
        status="confirmed", confidence=0.84, salience=0.76,
        formed_at="2026-11-25T10:00:00+09:00", last_confirmed_at="2026-12-01T10:00:00+09:00",
    )
    _seed_self_unit(
        service.store, memory_set_id=state["selected_memory_set_id"], memory_type="preference",
        predicate="likes_rain", summary_text="雨音を聞きながら過ごす時間が好き。",
        status="inferred", confidence=0.66, salience=0.65,
        qualifiers={"polarity": "positive"},
        formed_at="2026-11-28T10:00:00+09:00",
    )
    snapshot = service.get_current_state_inspection(token)
    self_profile = snapshot["current_state"]["self_profile"]
    assert len(self_profile["tendencies"]) == 1
    assert self_profile["tendencies"][0]["summary_text"] == "新しい道具を見ると仕組みを確かめたくなる。"
    assert self_profile["tendencies"][0]["polarity"] is None
    assert len(self_profile["preferences"]) == 1
    assert self_profile["preferences"][0]["summary_text"] == "雨音を聞きながら過ごす時間が好き。"
    assert self_profile["preferences"][0]["polarity"] == "positive"


def test_self_profile_reflection_failure_is_isolated_and_audited(tmp_path: Path):
    store, state = _make_store_and_state(tmp_path)
    ep1, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-01T21:00:00+09:00",
        user_text="a", assistant_text="b", salience=0.85,
    )
    ep2, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-02T21:00:00+09:00",
        user_text="c", assistant_text="d", salience=0.85,
    )
    ep3, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-03T21:00:00+09:00",
        user_text="e", assistant_text="f", salience=0.85,
    )
    llm = Mock(spec=LLMClient)
    llm.generate_memory_reflection_self_profile.side_effect = LLMError("provider error")
    llm.generate_memory_reflection_summary.side_effect = lambda **kw: {
        "summaries": [{"scope_ref": s["scope_ref"], "summary_text": None} for s in kw["source_pack"]["scopes"]]
    }
    consolidator = MemoryConsolidator(store=store, llm=llm)
    consolidator.vector_indexer.sync = Mock()

    result = consolidator.reflective.run(
        state=state,
        finished_at="2026-12-03T21:10:00+09:00",
        episode=ep3,
        memory_actions=[],
    )
    assert result["result_status"] == "no_change"
    sp = result["self_profile_reflection"]
    assert sp["result_status"] == "failed"
    assert sp["failure_stage"] == "generate_self_profile_updates"
    assert "provider error" in sp["failure_reason"]


def test_self_profile_confirmed_preferences_are_not_crowded_out_by_high_salience_inferred(tmp_path: Path):
    store, _ = _make_store_and_state(tmp_path)
    for i in range(14):
        _seed_self_unit(
            store,
            memory_set_id="memory_set:default",
            memory_type="preference",
            predicate=f"inferred_pref_{i}",
            summary_text=f"仮の好み{i}。",
            status="inferred",
            confidence=0.72,
            salience=round(0.99 - i * 0.01, 2),
            qualifiers={"polarity": "positive"},
            formed_at=f"2026-12-01T10:{i:02d}:00+09:00",
        )
    confirmed_low = _seed_self_unit(
        store,
        memory_set_id="memory_set:default",
        memory_type="preference",
        predicate="confirmed_pref_low",
        summary_text="確定済みの好み（低重要度）。",
        status="confirmed",
        confidence=0.82,
        salience=0.55,
        qualifiers={"polarity": "positive"},
        formed_at="2026-11-20T10:00:00+09:00",
        last_confirmed_at="2026-11-25T10:00:00+09:00",
    )
    confirmed_mid = _seed_self_unit(
        store,
        memory_set_id="memory_set:default",
        memory_type="preference",
        predicate="confirmed_pref_mid",
        summary_text="確定済みの好み（中重要度）。",
        status="confirmed",
        confidence=0.84,
        salience=0.62,
        qualifiers={"polarity": "positive"},
        formed_at="2026-11-21T10:00:00+09:00",
        last_confirmed_at="2026-11-26T10:00:00+09:00",
    )
    for i in range(6):
        _seed_self_unit(
            store,
            memory_set_id="memory_set:default",
            memory_type="tendency",
            predicate=f"inferred_tendency_{i}",
            summary_text=f"仮の性格傾向{i}。",
            status="inferred",
            confidence=0.7,
            salience=round(0.95 - i * 0.01, 2),
            formed_at=f"2026-12-01T11:{i:02d}:00+09:00",
        )
    confirmed_tendency = _seed_self_unit(
        store,
        memory_set_id="memory_set:default",
        memory_type="tendency",
        predicate="confirmed_tendency_low",
        summary_text="確定済みの性格傾向。",
        status="confirmed",
        confidence=0.85,
        salience=0.58,
        formed_at="2026-11-20T11:00:00+09:00",
        last_confirmed_at="2026-11-26T11:00:00+09:00",
    )

    ctx = build_self_profile_context(
        store=store,
        memory_set_id="memory_set:default",
        current_time="2026-12-02T10:00:00+09:00",
    )
    assert ctx is not None
    assert len(ctx["core_preferences"]) == 6
    assert [item["summary_text"] for item in ctx["core_preferences"][:2]] == [
        "確定済みの好み（中重要度）。",
        "確定済みの好み（低重要度）。",
    ]
    assert [item["status"] for item in ctx["core_preferences"][:2]] == ["confirmed", "confirmed"]
    assert all(item["status"] == "inferred" for item in ctx["core_preferences"][2:])
    assert len(ctx["tendencies"]) == SELF_TENDENCY_MAX_ACTIVE
    assert ctx["tendencies"][0]["summary_text"] == "確定済みの性格傾向。"
    assert ctx["tendencies"][0]["status"] == "confirmed"

    inspection = build_self_profile_inspection(
        store=store,
        memory_set_id="memory_set:default",
        current_time="2026-12-02T10:00:00+09:00",
    )
    assert len(inspection["preferences"]) == 12
    assert [item["memory_unit_id"] for item in inspection["preferences"][:2]] == [
        confirmed_mid["memory_unit_id"],
        confirmed_low["memory_unit_id"],
    ]
    assert len(inspection["tendencies"]) == SELF_TENDENCY_MAX_ACTIVE
    assert inspection["tendencies"][0]["memory_unit_id"] == confirmed_tendency["memory_unit_id"]


def test_self_profile_inferred_tendency_and_reflective_preference_require_new_reviewed_reinforce(tmp_path: Path):
    store, state = _make_store_and_state(tmp_path)
    base = datetime.now().astimezone()
    t1 = (base - timedelta(days=3)).isoformat(timespec="seconds")
    t2 = (base - timedelta(days=2)).isoformat(timespec="seconds")
    t3 = (base - timedelta(days=1)).isoformat(timespec="seconds")
    ep1, ev1 = _seed_episode_with_events(
        store,
        memory_set_id="memory_set:default",
        created_at=t1,
        user_text="静かな夜だね",
        assistant_text="ゆっくり聞けるから好きだよ。",
        summary_text="静かな夜に落ち着いたテンポで雑談した。",
        salience=0.85,
    )
    ep2, ev2 = _seed_episode_with_events(
        store,
        memory_set_id="memory_set:default",
        created_at=t2,
        user_text="今日も相談していい？",
        assistant_text="もちろん、最後まで聞くね。",
        summary_text="相談ごとを急がず最後まで聞いた。",
        salience=0.85,
    )
    ep3, ev3 = _seed_episode_with_events(
        store,
        memory_set_id="memory_set:default",
        created_at=t3,
        user_text="考えを整理したくて",
        assistant_text="順番に聞かせて。",
        summary_text="相手の話を遮らず整理を手伝った。",
        salience=0.85,
    )

    llm = Mock(spec=LLMClient)
    llm.generate_memory_reflection_summary.side_effect = lambda **kw: {
        "summaries": [{"scope_ref": s["scope_ref"], "summary_text": None} for s in kw["source_pack"]["scopes"]]
    }

    def approve_all_review(**kw):
        return {
            "reviews": [
                {
                    "candidate_ref": cand["candidate_ref"],
                    "reason_summary": "根拠と人格枠内整合を確認した。",
                    "evidence_supported": True,
                    "within_persona_bounds": True,
                    "beyond_persona_restatement": True,
                    "durable_and_distinct": True,
                }
                for cand in kw["source_pack"]["candidates"]
            ]
        }

    llm.review_memory_reflection_self_profile.side_effect = approve_all_review
    llm.generate_memory_reflection_self_profile.return_value = {
        "updates": [
            {
                "memory_type": "tendency",
                "operation": "create",
                "target_memory_ref": None,
                "predicate_hint": "patient_listening",
                "object_hint": None,
                "polarity": None,
                "summary_text": "相談では急がず最後まで聞いてから返す傾向がある。",
                "evidence_episode_refs": [ep1["episode_id"], ep2["episode_id"], ep3["episode_id"]],
                "evidence_event_refs": [ev1[1]["event_id"], ev2[1]["event_id"], ev3[1]["event_id"]],
                "persona_alignment_note": "相手を思いやる人格の枠内で聞き方の癖が育った。",
                "reason_summary": "3件のエピソードで同じ聞き方が反復した。",
            },
            {
                "memory_type": "preference",
                "operation": "create",
                "target_memory_ref": None,
                "predicate_hint": "likes_quiet_night",
                "object_hint": {"kind": "reference", "value": "topic:quiet_night"},
                "polarity": "positive",
                "summary_text": "静かな夜に落ち着いて話す時間を好む。",
                "evidence_episode_refs": [ep1["episode_id"], ep2["episode_id"], ep3["episode_id"]],
                "evidence_event_refs": [ev1[1]["event_id"], ev2[1]["event_id"], ev3[1]["event_id"]],
                "persona_alignment_note": "親しみやすい人格の枠内で静かな夜の好みが育った。",
                "reason_summary": "3件のエピソードで夜の会話への好意が反復した。",
            },
        ]
    }

    consolidator = MemoryConsolidator(store=store, llm=llm)
    consolidator.vector_indexer.sync = Mock()

    # Run 1: 3根拠で inferred の tendency / reflective preference を作成
    run1 = consolidator.reflective.run(
        state=state,
        finished_at=t3,
        episode=ep3,
        memory_actions=[],
    )
    assert run1["self_profile_reflection"]["adopted_count"] == 2
    profile1 = build_self_profile_inspection(
        store=store, memory_set_id="memory_set:default", current_time=t3,
    )
    assert profile1["tendencies"][0]["status"] == "inferred"
    assert profile1["preferences"][0]["status"] == "inferred"
    tendency_id = profile1["tendencies"][0]["memory_unit_id"]
    pref_id = profile1["preferences"][0]["memory_unit_id"]

    # Run 2: 更新候補が空かつ独立照合なしでは共通確定処理で confirmed に昇格しない
    t4 = (base + timedelta(days=1)).isoformat(timespec="seconds")
    t5 = (base + timedelta(days=1, hours=1)).isoformat(timespec="seconds")
    t6 = (base + timedelta(days=1, hours=2)).isoformat(timespec="seconds")
    _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at=t4,
        user_text="別の話題1", assistant_text="なるほどね。", summary_text="別件の会話1。", salience=0.85,
    )
    _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at=t5,
        user_text="別の話題2", assistant_text="そうなんだ。", summary_text="別件の会話2。", salience=0.85,
    )
    ep6, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at=t6,
        user_text="別の話題3", assistant_text="了解だよ。", summary_text="別件の会話3。", salience=0.85,
    )
    llm.review_memory_reflection_self_profile.reset_mock()
    llm.generate_memory_reflection_self_profile.return_value = {"updates": []}
    run2 = consolidator.reflective.run(
        state=state,
        finished_at=t6,
        episode=ep6,
        memory_actions=[],
    )
    assert run2["self_profile_reflection"]["result_status"] == "no_change"
    llm.review_memory_reflection_self_profile.assert_not_called()
    profile2 = build_self_profile_inspection(
        store=store, memory_set_id="memory_set:default", current_time=t6,
    )
    assert profile2["tendencies"][0]["status"] == "inferred"
    assert profile2["preferences"][0]["status"] == "inferred"

    # Run 3: 作成時と同じ既存エピソードだけを参照した reinforce は契約違反として拒否されスコアも増えない
    t7 = (base + timedelta(days=2)).isoformat(timespec="seconds")
    ep7, ev7 = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at=t7,
        user_text="今夜もゆっくり話そう", assistant_text="うん、最後まで聞くね。",
        summary_text="夜に落ち着いて話を聞いた。", salience=0.9,
    )
    prev_tendency_conf = profile2["tendencies"][0]["confidence"]
    prev_pref_conf = profile2["preferences"][0]["confidence"]
    llm.generate_memory_reflection_self_profile.return_value = {
        "updates": [
            {
                "memory_type": "tendency",
                "operation": "reinforce",
                "target_memory_ref": tendency_id,
                "predicate_hint": None,
                "object_hint": None,
                "polarity": None,
                "summary_text": None,
                "evidence_episode_refs": [ep1["episode_id"]],
                "evidence_event_refs": [ev1[1]["event_id"]],
                "persona_alignment_note": None,
                "reason_summary": "既存エピソードの再参照のみ。",
            },
            {
                "memory_type": "preference",
                "operation": "reinforce",
                "target_memory_ref": pref_id,
                "predicate_hint": None,
                "object_hint": None,
                "polarity": None,
                "summary_text": None,
                "evidence_episode_refs": [ep2["episode_id"]],
                "evidence_event_refs": [ev2[1]["event_id"]],
                "persona_alignment_note": None,
                "reason_summary": "既存エピソードの再参照のみ。",
            },
        ]
    }
    run3 = consolidator.reflective.run(
        state=state,
        finished_at=t7,
        episode=ep7,
        memory_actions=[],
    )
    assert run3["self_profile_reflection"]["result_status"] == "failed"
    assert run3["self_profile_reflection"]["failure_stage"] == "generate_self_profile_updates"
    assert "新しいエピソード" in run3["self_profile_reflection"]["failure_reason"]
    assert run3["self_profile_reflection"]["adopted_count"] == 0
    profile3 = build_self_profile_inspection(
        store=store, memory_set_id="memory_set:default", current_time=t7,
    )
    assert profile3["tendencies"][0]["status"] == "inferred"
    assert profile3["preferences"][0]["status"] == "inferred"
    assert profile3["tendencies"][0]["confidence"] == prev_tendency_conf
    assert profile3["preferences"][0]["confidence"] == prev_pref_conf

    # Run 4: 新しいエピソード（ep7, ep8）を添えて独立照合を通過した reinforce で confirmed へ昇格する
    t8 = (base + timedelta(days=3)).isoformat(timespec="seconds")
    ep8, ev8 = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at=t8,
        user_text="また夜に話せてよかった", assistant_text="こちらこそ、落ち着いた時間で好きだよ。",
        summary_text="静かな夜に再び最後まで話を聞いた。", salience=0.9,
    )
    llm.generate_memory_reflection_self_profile.return_value = {
        "updates": [
            {
                "memory_type": "tendency",
                "operation": "reinforce",
                "target_memory_ref": tendency_id,
                "predicate_hint": None,
                "object_hint": None,
                "polarity": None,
                "summary_text": None,
                "evidence_episode_refs": [ep7["episode_id"], ep8["episode_id"]],
                "evidence_event_refs": [ev7[1]["event_id"], ev8[1]["event_id"]],
                "persona_alignment_note": None,
                "reason_summary": "新しい夜の相談エピソードで傾向が再確認された。",
            },
            {
                "memory_type": "preference",
                "operation": "reinforce",
                "target_memory_ref": pref_id,
                "predicate_hint": None,
                "object_hint": None,
                "polarity": None,
                "summary_text": None,
                "evidence_episode_refs": [ep8["episode_id"]],
                "evidence_event_refs": [ev8[1]["event_id"]],
                "persona_alignment_note": None,
                "reason_summary": "新しい夜の会話エピソードで好みが再確認された。",
            },
        ]
    }
    run4 = consolidator.reflective.run(
        state=state,
        finished_at=t8,
        episode=ep8,
        memory_actions=[],
    )
    assert run4["self_profile_reflection"]["adopted_count"] == 2
    profile4 = build_self_profile_inspection(
        store=store, memory_set_id="memory_set:default", current_time=t8,
    )
    assert profile4["tendencies"][0]["status"] == "confirmed"
    assert profile4["preferences"][0]["status"] == "confirmed"


def test_self_profile_reflection_does_not_starve_when_every_turn_runs_reflection(tmp_path: Path, monkeypatch):
    import otomekairo.memory.reflection.consolidator as refl_consolidator_mod

    store, state = _make_store_and_state(tmp_path)
    llm = Mock(spec=LLMClient)
    llm.generate_memory_reflection_summary.side_effect = lambda **kw: {
        "summaries": [{"scope_ref": s["scope_ref"], "summary_text": None} for s in kw["source_pack"]["scopes"]]
    }
    captured_packs: list[dict] = []

    def fake_sp(**kw):
        captured_packs.append(kw["source_pack"])
        return {"updates": []}

    llm.generate_memory_reflection_self_profile.side_effect = fake_sp
    consolidator = MemoryConsolidator(store=store, llm=llm)
    consolidator.vector_indexer.sync = Mock()

    current_time = {"value": "2026-10-10T21:00:05+09:00"}
    monkeypatch.setattr(refl_consolidator_mod, "now_iso", lambda: current_time["value"])

    # Turn 1: 毎ターン relationship_change で一般内省が発火するが、1件目では自己内省は skipped
    ep1, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-10-10T21:00:00+09:00",
        user_text="1", assistant_text="a", salience=0.85,
    )
    r1 = consolidator.reflective.run(
        state=state, finished_at="2026-10-10T21:00:00+09:00", episode=ep1, memory_actions=[],
    )
    assert r1["started"] is True
    assert r1["self_profile_reflection"]["result_status"] == "skipped"

    # Turn 2: 前回自己内省以降に 2 件目が溜まったので飢餓せず発火する
    current_time["value"] = "2026-10-11T21:00:05+09:00"
    ep2, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-10-11T21:00:00+09:00",
        user_text="2", assistant_text="b", salience=0.85,
    )
    r2 = consolidator.reflective.run(
        state=state, finished_at="2026-10-11T21:00:00+09:00", episode=ep2, memory_actions=[],
    )
    assert r2["self_profile_reflection"]["result_status"] == "no_change"
    assert set(captured_packs[0]["new_episode_ids"]) == {ep1["episode_id"], ep2["episode_id"]}

    # Turn 3: Turn 2 で自己内省が走ったので新規 1 件では skipped
    current_time["value"] = "2026-10-12T21:00:05+09:00"
    ep3, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-10-12T21:00:00+09:00",
        user_text="3", assistant_text="c", salience=0.85,
    )
    r3 = consolidator.reflective.run(
        state=state, finished_at="2026-10-12T21:00:00+09:00", episode=ep3, memory_actions=[],
    )
    assert r3["self_profile_reflection"]["result_status"] == "skipped"

    # Turn 4: 新規 2 件（ep3, ep4）が溜まったので再度発火する
    current_time["value"] = "2026-10-13T21:00:05+09:00"
    ep4, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-10-13T21:00:00+09:00",
        user_text="4", assistant_text="d", salience=0.85,
    )
    r4 = consolidator.reflective.run(
        state=state, finished_at="2026-10-13T21:00:00+09:00", episode=ep4, memory_actions=[],
    )
    assert r4["self_profile_reflection"]["result_status"] == "no_change"
    assert set(captured_packs[1]["new_episode_ids"]) == {ep3["episode_id"], ep4["episode_id"]}


def test_self_profile_and_affect_schemas_include_guidance_descriptions():
    sp_schema = memory_reflection_self_profile_response_format()["json_schema"]["schema"]
    item_props = sp_schema["properties"]["updates"]["items"]["properties"]
    assert "null" in item_props["object_hint"].get("description", "")
    assert "tendency" in item_props["object_hint"].get("description", "")

    affect_schema = _episode_affect_schema()
    assert "英語小文字" in affect_schema["properties"]["affect_label"].get("description", "")


def test_inferred_self_profile_dormants_by_age_regardless_of_salience_while_confirmed_persists(
    tmp_path: Path, monkeypatch
):
    import otomekairo.memory.reflection.consolidator as refl_consolidator_mod

    store, state = _make_store_and_state(tmp_path)
    high_sal_inferred_pref = _seed_self_unit(
        store, memory_set_id="memory_set:default", memory_type="preference",
        predicate="old_inferred_pref", summary_text="35日間未再確認の仮の好み。",
        status="inferred", confidence=0.72, salience=0.78,
        qualifiers={"polarity": "positive"}, formed_at="2026-10-10T21:00:00+09:00",
    )
    high_sal_inferred_tendency = _seed_self_unit(
        store, memory_set_id="memory_set:default", memory_type="tendency",
        predicate="old_inferred_tendency", summary_text="49日間未再確認の仮の傾向。",
        status="inferred", confidence=0.68, salience=0.64,
        formed_at="2026-10-10T21:00:00+09:00",
    )
    confirmed_pref = _seed_self_unit(
        store, memory_set_id="memory_set:default", memory_type="preference",
        predicate="confirmed_pref", summary_text="確定済みの好み。",
        status="confirmed", confidence=0.86, salience=0.75,
        qualifiers={"polarity": "positive"},
        formed_at="2026-10-10T21:00:00+09:00", last_confirmed_at="2026-10-15T21:00:00+09:00",
    )
    confirmed_tendency = _seed_self_unit(
        store, memory_set_id="memory_set:default", memory_type="tendency",
        predicate="confirmed_tendency", summary_text="確定済みの性格傾向。",
        status="confirmed", confidence=0.86, salience=0.72,
        formed_at="2026-10-10T21:00:00+09:00", last_confirmed_at="2026-10-15T21:00:00+09:00",
    )

    monkeypatch.setattr(refl_consolidator_mod, "now_iso", lambda: "2026-12-05T22:00:05+09:00")
    ep, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-12-05T22:00:00+09:00",
        user_text="久しぶり", assistant_text="おかえり！", salience=0.85,
    )
    llm = Mock(spec=LLMClient)
    llm.generate_memory_reflection_summary.side_effect = lambda **kw: {
        "summaries": [{"scope_ref": s["scope_ref"], "summary_text": None} for s in kw["source_pack"]["scopes"]]
    }
    consolidator = MemoryConsolidator(store=store, llm=llm)
    consolidator.vector_indexer.sync = Mock()

    consolidator.reflective.run(
        state=state, finished_at="2026-12-05T22:00:00+09:00", episode=ep, memory_actions=[],
    )
    profile = build_self_profile_inspection(
        store=store, memory_set_id="memory_set:default", current_time="2026-12-05T22:05:00+09:00",
    )
    active_pref_ids = [item["memory_unit_id"] for item in profile["preferences"]]
    active_tendency_ids = [item["memory_unit_id"] for item in profile["tendencies"]]
    assert high_sal_inferred_pref["memory_unit_id"] not in active_pref_ids
    assert high_sal_inferred_tendency["memory_unit_id"] not in active_tendency_ids
    assert confirmed_pref["memory_unit_id"] in active_pref_ids
    assert confirmed_tendency["memory_unit_id"] in active_tendency_ids


def test_reflective_affect_state_aggregates_multi_day_case_insensitive_topic_without_double_update(
    tmp_path: Path, monkeypatch
):
    import otomekairo.memory.reflection.consolidator as refl_consolidator_mod

    store, state = _make_store_and_state(tmp_path)
    llm = Mock(spec=LLMClient)
    llm.generate_memory_reflection_summary.side_effect = lambda **kw: {
        "summaries": [{"scope_ref": s["scope_ref"], "summary_text": None} for s in kw["source_pack"]["scopes"]]
    }
    llm.generate_memory_reflection_self_profile.return_value = {"updates": []}
    consolidator = MemoryConsolidator(store=store, llm=llm)
    consolidator.vector_indexer.sync = Mock()

    current_time = {"value": "2026-10-10T21:00:05+09:00"}
    monkeypatch.setattr(refl_consolidator_mod, "now_iso", lambda: current_time["value"])

    # Day 1: topic 感情 1 件目（大文字混じり 'Calm'）→ 内省が走るが 1 件なので未作成
    ep1, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-10-10T21:00:00+09:00",
        user_text="ほうじ茶", assistant_text="落ち着くね", salience=0.85,
        episode_affects=[{
            "target_scope_type": "topic", "target_scope_key": "topic:hojicha",
            "affect_label": "Calm", "vad": {"v": 0.6, "a": -0.2, "d": 0.2},
            "intensity": 0.7, "confidence": 0.85, "summary_text": "ほうじ茶で落ち着いた。",
        }],
    )
    r1 = consolidator.reflective.run(
        state=state, finished_at="2026-10-10T21:00:00+09:00", episode=ep1, memory_actions=[],
    )
    assert r1["affect_state_update"]["created_affect_state_ids"] == []

    # Day 3（48時間後）: topic 感情 2 件目（小文字 'calm'）→ 14日窓で合算されて affect_state が作成される
    current_time["value"] = "2026-10-12T21:00:05+09:00"
    ep2, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-10-12T21:00:00+09:00",
        user_text="またほうじ茶", assistant_text="ほっとするね", salience=0.85,
        episode_affects=[{
            "target_scope_type": "topic", "target_scope_key": "topic:hojicha",
            "affect_label": "calm", "vad": {"v": 0.7, "a": -0.2, "d": 0.2},
            "intensity": 0.8, "confidence": 0.9, "summary_text": "再びほうじ茶で落ち着いた。",
        }],
    )
    r2 = consolidator.reflective.run(
        state=state, finished_at="2026-10-12T21:00:00+09:00", episode=ep2, memory_actions=[],
    )
    assert len(r2["affect_state_update"]["created_affect_state_ids"]) == 1
    affects = store.list_affect_states_for_context(memory_set_id="memory_set:default", limit=10)
    topic_affect = next(a for a in affects if a["target_scope_key"] == "topic:hojicha")
    assert topic_affect["affect_label"] == "calm"

    # Day 4: 新しい topic 感情がない回は過去エピソードで二重更新されない
    current_time["value"] = "2026-10-13T21:00:05+09:00"
    ep3, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-10-13T21:00:00+09:00",
        user_text="散歩した", assistant_text="いいね", salience=0.85,
    )
    r3 = consolidator.reflective.run(
        state=state, finished_at="2026-10-13T21:00:00+09:00", episode=ep3, memory_actions=[],
    )
    assert r3["affect_state_update"]["updated_affect_state_ids"] == []
    assert r3["affect_state_update"]["result_status"] == "no_change"


def test_self_profile_reflection_ignores_routine_affect_updates_and_marks_new_episodes(
    tmp_path: Path, monkeypatch
):
    import otomekairo.memory.reflection.consolidator as refl_consolidator_mod

    store, state = _make_store_and_state(tmp_path)
    llm = Mock(spec=LLMClient)
    llm.generate_memory_reflection_summary.side_effect = lambda **kw: {
        "summaries": [{"scope_ref": s["scope_ref"], "summary_text": None} for s in kw["source_pack"]["scopes"]]
    }
    captured_packs: list[dict] = []

    def fake_sp(**kw):
        captured_packs.append(kw["source_pack"])
        return {"updates": []}

    llm.generate_memory_reflection_self_profile.side_effect = fake_sp
    consolidator = MemoryConsolidator(store=store, llm=llm)
    consolidator.vector_indexer.sync = Mock()

    current_time = {"value": "2026-10-10T21:00:05+09:00"}
    monkeypatch.setattr(refl_consolidator_mod, "now_iso", lambda: current_time["value"])

    # Turn 1 & 2: warmth affect_state を作成（created）しつつ自己内省が1回走る
    ep1, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-10-10T21:00:00+09:00",
        user_text="1", assistant_text="a", salience=0.85,
        episode_affects=[{
            "target_scope_type": "relationship", "target_scope_key": "self|person:1",
            "affect_label": "warmth", "vad": {"v": 0.6, "a": 0.1, "d": 0.2},
            "intensity": 0.7, "confidence": 0.9, "summary_text": "温かい。",
        }],
    )
    consolidator.reflective.run(
        state=state, finished_at="2026-10-10T21:00:00+09:00", episode=ep1, memory_actions=[],
    )
    current_time["value"] = "2026-10-11T21:00:05+09:00"
    ep2, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-10-11T21:00:00+09:00",
        user_text="2", assistant_text="b", salience=0.85,
        episode_affects=[{
            "target_scope_type": "relationship", "target_scope_key": "self|person:1",
            "affect_label": "warmth", "vad": {"v": 0.7, "a": 0.1, "d": 0.2},
            "intensity": 0.8, "confidence": 0.9, "summary_text": "温かい。",
        }],
    )
    r2 = consolidator.reflective.run(
        state=state, finished_at="2026-10-11T21:00:00+09:00", episode=ep2, memory_actions=[],
    )
    assert r2["affect_state_update"]["created_affect_state_ids"]
    assert r2["self_profile_reflection"]["result_status"] == "no_change"
    assert len(captured_packs) == 1

    # Turn 3: 既存 warmth が routine updated になっても新規エピソード1件だけなら自己内省は skipped
    current_time["value"] = "2026-10-12T21:00:05+09:00"
    ep3, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-10-12T21:00:00+09:00",
        user_text="3", assistant_text="c", salience=0.85,
        episode_affects=[{
            "target_scope_type": "relationship", "target_scope_key": "self|person:1",
            "affect_label": "warmth", "vad": {"v": 0.7, "a": 0.1, "d": 0.2},
            "intensity": 0.8, "confidence": 0.9, "summary_text": "温かい。",
        }],
    )
    r3 = consolidator.reflective.run(
        state=state, finished_at="2026-10-12T21:00:00+09:00", episode=ep3, memory_actions=[],
    )
    assert r3["affect_state_update"]["updated_affect_state_ids"]
    assert r3["self_profile_reflection"]["result_status"] == "skipped"
    assert len(captured_packs) == 1

    # Turn 4: 新規エピソード 2 件目が揃うと発火し、is_new_since_last_reflection が正しく付く
    current_time["value"] = "2026-10-13T21:00:05+09:00"
    ep4, _ = _seed_episode_with_events(
        store, memory_set_id="memory_set:default", created_at="2026-10-13T21:00:00+09:00",
        user_text="4", assistant_text="d", salience=0.85,
    )
    r4 = consolidator.reflective.run(
        state=state, finished_at="2026-10-13T21:00:00+09:00", episode=ep4, memory_actions=[],
    )
    assert r4["self_profile_reflection"]["result_status"] == "no_change"
    assert len(captured_packs) == 2
    by_ep = {ep["episode_id"]: ep["is_new_since_last_reflection"] for ep in captured_packs[1]["episodes"]}
    assert by_ep[ep1["episode_id"]] is False
    assert by_ep[ep2["episode_id"]] is False
    assert by_ep[ep3["episode_id"]] is True
    assert by_ep[ep4["episode_id"]] is True


def test_sync_self_preference_merges_minor_value_wording_differences_without_duplicating(tmp_path: Path):
    store, _ = _make_store_and_state(tmp_path)
    existing = _seed_self_unit(
        store,
        memory_set_id="memory_set:default",
        memory_type="preference",
        predicate="preference:curiosity_in_mechanical_instrument_structure",
        object_ref_or_value="楽器や道具の中身や回路の仕組みを覗くことにワクワクする",
        summary_text="楽器や道具の中身や仕組みを覗くことにワクワクする好みを持ち、機械的な好奇心が高い。",
        status="confirmed",
        confidence=0.92,
        salience=0.9,
        qualifiers={
            "source": "self_preference",
            "object_kind": "value",
            "polarity": "positive",
            "supporting_episode_ids": ["episode:1"],
        },
        formed_at="2026-09-14T21:15:00+09:00",
        last_confirmed_at="2026-10-14T21:40:00+09:00",
    )
    consolidator = MemoryConsolidator(store=store, llm=Mock(spec=LLMClient))

    # 同一 predicate・同一 summary・同一 polarity で object 表現が3文字だけ違う候補は reinforce へ統合される
    same_summary_cand = {
        "memory_type": "preference",
        "scope": "self",
        "subject_hint": "self",
        "predicate_hint": "preference:curiosity_in_mechanical_instrument_structure",
        "object_hint": {"kind": "value", "value": "楽器や道具の中身や仕組みを覗くことにワクワクする"},
        "qualifiers_hint": {
            "source": "self_preference",
            "polarity": "positive",
            "supporting_episode_ids": ["episode:2"],
        },
        "summary_text": "楽器や道具の中身や仕組みを覗くことにワクワクする好みを持ち、機械的な好奇心が高い。",
        "evidence_text": "機械の構造を見てワクワクすると表明した。",
        "confidence_hint": "high",
    }
    actions = consolidator.action_resolver.resolve_memory_actions_batch(
        memory_set_id="memory_set:default",
        finished_at="2026-11-09T21:20:00+09:00",
        event_ids=["event:100"],
        cycle_ids=["cycle:100"],
        candidates=[same_summary_cand],
        embedding_definition=None,
    )
    assert len(actions) == 1
    assert actions[0]["operation"] == "reinforce"
    assert actions[0]["memory_unit_id"] == existing["memory_unit_id"]
    assert actions[0]["memory_unit"]["qualifiers"]["supporting_episode_ids"] == ["episode:1", "episode:2"]

    # 一方、汎用 predicate（例: likes）で別対象・別本文の候補は上書き（refine）せず独立に create される
    generic_existing = _seed_self_unit(
        store,
        memory_set_id="memory_set:default",
        memory_type="preference",
        predicate="likes",
        object_ref_or_value="強炭酸レモネード",
        summary_text="夏の強炭酸レモネードの爽快さを好む。",
        status="inferred",
        confidence=0.72,
        salience=0.78,
        qualifiers={
            "source": "self_preference",
            "object_kind": "value",
            "polarity": "positive",
            "supporting_episode_ids": ["episode:10"],
        },
        formed_at="2026-09-06T19:30:00+09:00",
    )
    distinct_topic_cand = {
        "memory_type": "preference",
        "scope": "self",
        "subject_hint": "self",
        "predicate_hint": "likes",
        "object_hint": {"kind": "value", "value": "スパイシーなチャイ"},
        "qualifiers_hint": {
            "source": "self_preference",
            "polarity": "positive",
            "supporting_episode_ids": ["episode:20"],
        },
        "summary_text": "スパイスティーのピリッとした刺激と香りを好む。",
        "evidence_text": "スパイシーなチャイへの好みを表明した。",
        "confidence_hint": "high",
    }
    actions_distinct = consolidator.action_resolver.resolve_memory_actions_batch(
        memory_set_id="memory_set:default",
        finished_at="2026-09-20T21:30:00+09:00",
        event_ids=["event:101"],
        cycle_ids=["cycle:101"],
        candidates=[distinct_topic_cand],
        embedding_definition=None,
    )
    assert len(actions_distinct) == 1
    assert actions_distinct[0]["operation"] == "create"
    assert actions_distinct[0]["memory_unit_id"] != generic_existing["memory_unit_id"]
