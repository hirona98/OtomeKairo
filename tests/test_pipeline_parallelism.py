from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from otomekairo.llm.client import LLMClient
from otomekairo.llm.contexts import CurrentInput
from otomekairo.llm.contracts import LLMError, build_decision_target_stances_for_kind
from otomekairo.recall.builder import RecallPackSelectionError
from otomekairo.service.app import OtomeKairoService


def _conversation_payload(text: str = "今日は寒いね、ちょっと疲れた") -> dict:
    return {
        "message_id": "chat_message:parallel-test",
        "text": text,
        "interaction_context": {
            "interaction_ref": "interaction:parallel-test",
            "speaker_ref": "person:test",
            "participants": [{"person_ref": "person:test", "display_name": "テスト"}],
        },
    }


class PipelineParallelismTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.service = OtomeKairoService(Path(self.temp_dir.name))
        self.state = self.service.store.read_state()
        preset_id = self.state["selected_model_preset_id"]
        self.state["model_presets"][preset_id]["model"] = "mock"
        memory_set_id = self.state["selected_memory_set_id"]
        self.state["memory_sets"][memory_set_id]["embedding"]["model"] = "mock"
        self.state["wake_policy"] = {
            "mode": "disabled",
            "interval_seconds": 300,
            "observations": [
                {
                    "observation_id": "observation:desktop",
                    "enabled": True,
                    "capability_id": "vision.capture",
                    "input": {"vision_source_id": "vision_source:desktop", "mode": "still"},
                }
            ],
        }
        self.state["camera_sources"] = {}

    def test_world_state_source_selection_runs_once_after_interpretation_in_parallel_with_recall(self) -> None:
        self.state["wake_policy"]["observations"] = []
        barrier = threading.Barrier(2, timeout=5.0)
        interpretation_complete = threading.Event()
        original_interpretation = self.service._interpret_observation_inputs
        original_recall = self.service._build_pipeline_recall_inputs

        def interpret(**kwargs):
            result = original_interpretation(**kwargs)
            interpretation_complete.set()
            return result

        def recall(**kwargs):
            barrier.wait()
            return original_recall(**kwargs)

        def fake_source_selection(**_kwargs):
            self.assertTrue(interpretation_complete.is_set())
            barrier.wait()
            return {
                "reported_states": [
                    {
                        "state_type": "body",
                        "summary_text": "少し疲れている。",
                        "evidence_text": "ちょっと疲れた",
                    }
                ]
            }

        with (
            patch.object(self.service, "_require_token", return_value=self.state),
            patch.object(self.service, "_interpret_observation_inputs", side_effect=interpret),
            patch.object(self.service, "_build_pipeline_recall_inputs", side_effect=recall),
            patch.object(
                LLMClient,
                "generate_world_state_source_selection",
                side_effect=fake_source_selection,
            ) as select,
        ):
            response = self.service.handle_conversation(None, _conversation_payload())

        self.assertEqual(response["result_kind"], "speech")
        select.assert_called_once()

    def test_interpretation_failure_skips_source_selection_and_releases_foreground(self) -> None:
        self.state["wake_policy"]["observations"] = []
        with (
            patch.object(self.service, "_require_token", return_value=self.state),
            patch.object(LLMClient, "generate_world_state_source_selection", return_value={"reported_states": []}) as select,
        ):
            with patch.object(
                self.service, "_interpret_observation_inputs", side_effect=LLMError("interpretation failed"),
            ):
                failure = self.service.handle_conversation(None, _conversation_payload())
            self.assertEqual(failure["result_kind"], "internal_failure")
            select.assert_not_called()
            self.assertFalse(self.service._cycle_coordinator.snapshot()["active"])

            next_payload = {**_conversation_payload(), "message_id": "chat_message:next"}
            response = self.service.handle_conversation(None, next_payload)
            self.assertEqual(response["result_kind"], "speech")
            select.assert_called_once()

    def test_world_state_source_selection_failure_stays_in_world_state_boundary(self) -> None:
        with (
            patch.object(self.service, "_require_token", return_value=self.state),
            patch.object(
                self.service,
                "_run_wake_policy_observation",
                return_value={
                    "observation_id": "observation:desktop",
                    "capability_id": "vision.capture",
                    "vision_source_id": "vision_source:desktop",
                    "status": "skipped",
                    "skip_reason": "idle",
                    "reason_summary": "操作なし。",
                },
            ),
            patch.object(
                LLMClient,
                "generate_world_state_source_selection",
                side_effect=LLMError("source selection failed"),
            ),
        ):
            response = self.service.handle_conversation(None, _conversation_payload())

        self.assertEqual(response["result_kind"], "speech")
        trace = self.service.store.get_cycle_trace(response["cycle_id"])
        assert trace is not None
        self.assertEqual(trace["world_state_trace"]["result_status"], "failed")
        self.assertIn("source selection failed", trace["world_state_trace"]["failure_reason"])

    def test_state_refresh_and_recall_run_in_parallel_during_input_pipeline(self) -> None:
        barrier = threading.Barrier(2, timeout=2.0)
        original_refresh = self.service._refresh_observation_states
        original_recall = self.service._build_pipeline_recall_inputs

        def wrapped_refresh(*args, **kwargs):
            barrier.wait()
            return original_refresh(*args, **kwargs)

        def wrapped_recall(*args, **kwargs):
            barrier.wait()
            return original_recall(*args, **kwargs)

        with (
            patch.object(self.service, "_require_token", return_value=self.state),
            patch.object(
                self.service,
                "_run_wake_policy_observation",
                return_value={
                    "observation_id": "observation:desktop",
                    "capability_id": "vision.capture",
                    "vision_source_id": "vision_source:desktop",
                    "status": "skipped",
                    "skip_reason": "idle",
                    "reason_summary": "操作なし。",
                },
            ),
            patch.object(self.service, "_refresh_observation_states", side_effect=wrapped_refresh),
            patch.object(self.service, "_build_pipeline_recall_inputs", side_effect=wrapped_recall),
        ):
            response = self.service.handle_conversation(None, _conversation_payload())

        self.assertEqual(response["result_kind"], "speech")

    def test_parallel_state_refresh_completes_cleanly_before_recall_error_propagates(self) -> None:
        recall_failed = threading.Event()
        refresh_finished = threading.Event()
        original_refresh = self.service._refresh_observation_states

        def slow_refresh(*args, **kwargs):
            recall_failed.wait(timeout=2.0)
            result = original_refresh(*args, **kwargs)
            refresh_finished.set()
            return result

        def failing_recall(*_args, **_kwargs):
            recall_failed.set()
            raise RecallPackSelectionError(
                "recall failed",
                recall_hint_summary={},
                recall_pack_selection={"status": "failed"},
                failure_stage="recall_pack_selection",
            )

        with (
            patch.object(self.service, "_require_token", return_value=self.state),
            patch.object(
                self.service,
                "_run_wake_policy_observation",
                return_value={
                    "observation_id": "observation:desktop",
                    "capability_id": "vision.capture",
                    "vision_source_id": "vision_source:desktop",
                    "status": "skipped",
                    "skip_reason": "idle",
                    "reason_summary": "操作なし。",
                },
            ),
            patch.object(self.service, "_refresh_observation_states", side_effect=slow_refresh),
            patch.object(self.service, "_build_pipeline_recall_inputs", side_effect=failing_recall),
        ):
            response = self.service.handle_conversation(None, _conversation_payload())

        self.assertEqual(response["result_kind"], "internal_failure")
        # 想起エラーの送出前に状態更新スレッドが確実に合流済みであること。
        self.assertTrue(refresh_finished.is_set())

    def test_separated_activity_decisions_run_in_parallel_with_alignment_retry(self) -> None:
        barrier = threading.Barrier(2, timeout=2.0)
        self_calls = 0

        def make_decision(kind: str, scope: str, *, speech_text: str | None = None) -> dict:
            payload = {
                "kind": kind,
                "reason_summary": f"{scope} decision",
                "speech_text": speech_text,
                "speech_stance": "direct_response" if speech_text else None,
                "share_scope": "current_interaction" if speech_text else None,
                "capability_request": None,
                "autonomous_run": (
                    {
                        "goal_summary": "活動を少し進める。",
                        "completion_condition": "完了したら終える。",
                        "coordination": {"mode": "start_new", "target_run_ids": [], "reason_summary": "新規"},
                        "first_step": {
                            "action_kind": "noop",
                            "reason_summary": "最初の確認。",
                            "speech_text": None,
                            "capability_request": None,
                            "wait_seconds": None,
                        },
                    }
                    if kind == "autonomous_run"
                    else None
                ),
                "pending_intent": None,
                "foreground_selection": {
                    "primary_factor_ref": "activity:test",
                    "supporting_factor_refs": [],
                    "suppressed_factors": [],
                    "summary_text": "主根拠。",
                },
                "target_stances": build_decision_target_stances_for_kind(
                    kind,
                    required_targets=(scope,),
                    reason_summary=f"{scope} stance",
                ),
            }
            return payload

        def fake_generate_decision(*, context, **_kwargs):
            nonlocal self_calls
            if context.comparison_scope == "self_activity":
                self_calls += 1
                if self_calls == 1:
                    barrier.wait()
                return make_decision("autonomous_run", "self_activity")
            if context.comparison_scope == "outward_speech":
                barrier.wait()
                return make_decision("speech", "outward_speech", speech_text="ちょっと静かだね。")
            raise AssertionError(f"unexpected scope: {context.comparison_scope}")

        review_outcomes = iter(
            [
                {"outcome": "reject", "reason_summary": "主根拠を見直す必要がある。"},
                {"outcome": "allow", "reason_summary": "主根拠と整合している。"},
            ]
        )

        current_input = CurrentInput(
            sender_kind="system",
            sender_ref=None,
            source_kind="background_thinking",
            response_target_refs=(),
            interaction_context=None,
            text="定期思考。",
        )
        workspace_candidates = [
            {
                "factor_ref": "activity:test",
                "kind": "periodic_thought_topic",
                "source": "periodic_thought_topic",
                "summary_text": "活動トピック。",
                "metadata": {"topic_id": "test"},
            }
        ]
        persona_context = self.service._build_selected_persona_context(
            state=self.state,
            role="decision_generation",
        )

        with (
            patch.object(LLMClient, "generate_decision", side_effect=fake_generate_decision),
            patch.object(
                self.service,
                "_review_self_activity_alignment",
                side_effect=lambda **_kwargs: next(review_outcomes),
            ),
        ):
            composed = self.service._run_separated_activity_decisions(
                model_config={"model": "mock"},
                persona_context=persona_context,
                input_text=current_input.text,
                current_input=current_input,
                trigger_kind="background_thinking",
                recent_turns=[],
                time_context={"current_time_text": "12:00"},
                affect_context={},
                drive_state_summary={},
                foreground_world_state=[],
                activity_context=None,
                ongoing_action_summary=None,
                autonomous_run_summaries=[],
                capability_decision_view=[],
                agent_skill_context=None,
                initiative_context=None,
                capability_result_context=None,
                current_visual_observations=[],
                recall_hint={},
                recall_pack={},
                self_state_context={},
                relationship_context={},
                prediction_error_context={},
                default_mode_context={},
                self_activity_recall_pack={},
                self_activity_recall_hint={},
                workspace_candidate_pool=workspace_candidates,
                cycle_label="test-sep",
            )

        self.assertEqual(self_calls, 2)
        self.assertEqual(len(composed["activity_alignment_reviews"]), 2)
        self.assertEqual(composed["activity_alignment_reviews"][0]["outcome"], "reject")
        self.assertEqual(composed["activity_alignment_reviews"][1]["outcome"], "allow")
        self.assertEqual(composed["separated_comparisons"]["self_activity"]["kind"], "autonomous_run")
        self.assertEqual(
            composed["separated_comparisons"]["outward_speech"]["speech_text"],
            "ちょっと静かだね。",
        )

    def test_early_speech_and_tts_delivery_fires_before_memory_consolidation(self) -> None:
        events: list[str] = []
        original_attach = self.service._attach_response_audio_delivery
        original_finalize = self.service._finalize_memory_trace

        def tracked_attach(response, *, source_kind):
            events.append(f"speech_delivered:{source_kind}")
            return original_attach(response, source_kind=source_kind)

        def tracked_finalize(*args, **kwargs):
            events.append("memory_consolidation_started")
            return original_finalize(*args, **kwargs)

        with (
            patch.object(self.service, "_require_token", return_value=self.state),
            patch.object(
                self.service,
                "_run_wake_policy_observation",
                return_value={
                    "observation_id": "observation:desktop",
                    "capability_id": "vision.capture",
                    "vision_source_id": "vision_source:desktop",
                    "status": "skipped",
                    "skip_reason": "idle",
                    "reason_summary": "操作なし。",
                },
            ),
            patch.object(self.service, "_attach_response_audio_delivery", side_effect=tracked_attach),
            patch.object(self.service, "_finalize_memory_trace", side_effect=tracked_finalize),
        ):
            response = self.service.handle_conversation(None, _conversation_payload())

        self.assertEqual(response["result_kind"], "speech")
        self.assertEqual(events, ["speech_delivered:conversation", "memory_consolidation_started"])

    def test_deferred_audio_callback_fires_once_before_memory_consolidation(self) -> None:
        events: list[str] = []
        original_finalize = self.service._finalize_memory_trace

        def on_speech_ready(payload: dict) -> None:
            events.append(f"on_speech_ready:{payload['result_kind']}")

        def tracked_finalize(*args, **kwargs):
            events.append("memory_consolidation_started")
            return original_finalize(*args, **kwargs)

        with (
            patch.object(self.service, "_require_token", return_value=self.state),
            patch.object(
                self.service,
                "_run_wake_policy_observation",
                return_value={
                    "observation_id": "observation:desktop",
                    "capability_id": "vision.capture",
                    "vision_source_id": "vision_source:desktop",
                    "status": "skipped",
                    "skip_reason": "idle",
                    "reason_summary": "操作なし。",
                },
            ),
            patch.object(self.service, "_finalize_memory_trace", side_effect=tracked_finalize),
        ):
            response = self.service.handle_conversation(
                None,
                _conversation_payload(),
                defer_audio_delivery=True,
                on_speech_ready=on_speech_ready,
            )

        self.assertEqual(response["result_kind"], "speech")
        self.assertEqual(events, ["on_speech_ready:speech", "memory_consolidation_started"])


if __name__ == "__main__":
    unittest.main()
