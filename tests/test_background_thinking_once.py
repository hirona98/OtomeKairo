from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from otomekairo.service.app import OtomeKairoService


class BackgroundThinkingOnceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.service = OtomeKairoService(root_dir=Path(self.temp_dir.name))
        self.token = "test-token"
        state = self.service.store.read_state()
        state["console_access_token"] = self.token
        state["model_presets"][state["selected_model_preset_id"]]["model"] = "mock-test"
        state["wake_policy"]["observations"] = []
        self.service.store.write_state(state)

    def test_manual_cycle_runs_with_saved_observations_even_without_schedule_due(self) -> None:
        for mode in ("disabled", "interval"):
            with self.subTest(mode=mode):
                state = self.service.store.read_state()
                state["wake_policy"]["mode"] = mode
                state["wake_policy"]["interval_seconds"] = 3600
                self.service.store.write_state(state)
                self.service._wake_runtime_state["retry_after"] = "2999-01-01T00:00:00+09:00"
                self.assertTrue(
                    self.service._wake_is_due(
                        state=state,
                        current_time=self.service._now_iso(),
                    )["should_skip"]
                )

                with (
                    patch.object(
                        self.service,
                        "_run_wake_policy_observations",
                        side_effect=lambda **kwargs: kwargs["client_context"],
                    ) as observations,
                    patch.object(
                        self.service,
                        "_run_autonomous_initiative_entry_check",
                        side_effect=lambda **kwargs: kwargs["client_context"],
                    ),
                    patch.object(self.service, "_has_autonomous_initiative_context", return_value=False),
                ):
                    result = self.service.trigger_background_thinking_once(self.token)

                self.assertEqual(result["result_kind"], "noop")
                observations.assert_called_once()
                self.assertTrue(observations.call_args.kwargs["for_background_thinking"])
                trace = self.service.store.get_cycle_trace(result["cycle_id"])
                self.assertEqual(trace["input_trace"]["current_input"]["source_kind"], "background_thinking")
                self.assertEqual(trace["input_trace"]["current_input"]["response_target_refs"], [])
                runtime = self.service._wake_runtime_state
                self.assertEqual(runtime["last_wake_at"], trace["cycle_summary"]["started_at"])
                self.assertEqual(runtime["interval_started_at"], runtime["last_wake_at"])
                self.assertIsNone(runtime["retry_after"])

    def test_manual_cycle_is_skipped_while_foreground_cycle_is_active(self) -> None:
        self.service._cycle_coordinator.enter_foreground()
        try:
            result = self.service.trigger_background_thinking_once(self.token)
        finally:
            self.service._cycle_coordinator.leave_foreground()

        self.assertEqual(result["result_kind"], "skipped")
        self.assertEqual(result["reason_code"], "foreground_cycle_active")
        self.assertIsNone(result["cycle_id"])
        self.assertIsNone(self.service._wake_runtime_state["last_wake_at"])

    def test_foreground_wait_during_entry_skip_preserves_schedule(self) -> None:
        started_at = "2026-11-23T12:00:00+09:00"
        previous_wake_at = "2026-11-23T11:50:00+09:00"
        state = self.service.store.read_state()
        state["wake_policy"].update(mode="interval", interval_seconds=300)
        runtime = self.service._wake_runtime_state

        for retryable_failure in (False, True):
            with self.subTest(retryable_failure=retryable_failure):
                runtime.update(last_wake_at=previous_wake_at, interval_started_at=previous_wake_at, retry_after=None)
                coordinator = self.service._cycle_coordinator
                enqueue_foreground = True

                def skip_entry(**kwargs):
                    waiters.return_value = enqueue_foreground
                    return {
                        **kwargs["client_context"],
                        "initiative_entry_check": {
                            "entry_kind": "skip",
                            "entry_basis": "observation_only",
                            "reason_summary": "入口を見送る。",
                        },
                    }

                with (
                    patch.object(self.service, "_now_iso", return_value=started_at),
                    patch.object(coordinator, "has_foreground_waiters", return_value=False) as waiters,
                    patch.object(self.service, "_run_autonomous_initiative_entry_check", side_effect=skip_entry),
                    patch.object(
                        self.service, "_client_context_has_retryable_wake_observation_failure",
                        return_value=retryable_failure,
                    ),
                    patch.object(self.service, "_run_input_pipeline") as run_input,
                ):
                    response = self.service._execute_wake_cycle(
                        state=state,
                        client_context={"source": "background_thinking_scheduler"},
                        trigger_kind="background_thinking",
                    )

                    self.assertEqual(response["result_kind"], "noop")
                    trace = self.service.store.get_cycle_trace(response["cycle_id"])
                    self.assertIn("定期思考を中断", trace["decision_trace"]["reason_summary"])
                    self.assertIn("observation_snapshot", trace["input_trace"])
                    self.assertEqual(runtime["last_wake_at"], previous_wake_at)
                    self.assertEqual(runtime["interval_started_at"], previous_wake_at)
                    self.assertIsNone(runtime["retry_after"])
                    self.assertFalse(self.service._wake_is_due(state=state, current_time=started_at)["should_skip"])

                    enqueue_foreground = False
                    waiters.return_value = False
                    self.service._execute_scheduled_background_thinking(state=state)
                    run_input.assert_not_called()

                if retryable_failure:
                    self.assertEqual(runtime["last_wake_at"], previous_wake_at)
                    self.assertEqual(runtime["interval_started_at"], previous_wake_at)
                    self.assertEqual(runtime["retry_after"], "2026-11-23T12:00:05+09:00")
                else:
                    self.assertEqual(runtime["last_wake_at"], started_at)
                    self.assertEqual(runtime["interval_started_at"], started_at)
                    self.assertIsNone(runtime["retry_after"])

    def test_selected_candidate_stays_at_nineteen_when_preempted(self) -> None:
        started_at = "2026-11-23T12:00:00+09:00"
        created_at = "2026-11-23T11:59:00+09:00"
        memory_set_id = self.service.store.read_state()["selected_memory_set_id"]
        candidate = self.service._apply_pending_intent_candidate(
            cycle_id="cycle:create",
            memory_set_id=memory_set_id,
            occurred_at=created_at,
            decision={
                "kind": "pending_intent",
                "reason_summary": "後で見直す。",
                "pending_intent": {
                    "intent_kind": "followup",
                    "intent_summary": "状況を確認する。",
                    "dedupe_key": "pending_intent:test:followup",
                },
            },
        )
        candidate_id = candidate["candidate_id"]
        for _ in range(19):
            self.service._record_pending_intent_candidate_evaluation(
                candidate_id=candidate_id, current_time=created_at,
            )
        coordinator = self.service._cycle_coordinator

        def select_candidate(*, source_pack, **_):
            return {
                "selected_candidate_ref": source_pack["candidates"][0]["candidate_ref"],
                "selection_reason": "候補を見直す。",
            }

        def interrupt_observations(**kwargs):
            waiters.return_value = True
            return kwargs["client_context"]

        def decide_noop(**kwargs):
            return self.service._noop_pipeline(
                state=kwargs["state"], started_at=kwargs["started_at"], reason_summary="今回は見送る。",
            )

        with (
            patch.object(self.service, "_now_iso", return_value=started_at),
            patch.object(type(self.service.llm), "generate_pending_intent_selection", side_effect=select_candidate),
            patch.object(self.service, "_run_input_pipeline", side_effect=decide_noop) as run_input,
        ):
            before = self.service._pending_intent_candidate_pool(
                memory_set_id=memory_set_id, current_time=started_at,
            )[0]
            with (
                patch.object(coordinator, "has_foreground_waiters", return_value=False) as waiters,
                patch.object(self.service, "_run_wake_policy_observations", side_effect=interrupt_observations),
                patch.object(self.service, "_should_consolidate_spontaneous_cycle", return_value=True) as consolidate,
            ):
                result = self.service.trigger_background_thinking_once(self.token)
            self.assertEqual(result["result_kind"], "noop")
            trace = self.service.store.get_cycle_trace(result["cycle_id"])
            self.assertEqual(trace["input_trace"]["pending_intent_selection"]["selected_candidate_id"], candidate_id)
            after = self.service._pending_intent_candidate_pool(
                memory_set_id=memory_set_id, current_time=started_at,
            )[0]
            self.assertEqual(after, before)
            self.assertEqual(after["consecutive_evaluation_count"], 19)
            run_input.assert_not_called()
            consolidate.assert_not_called()

            result = self.service.trigger_background_thinking_once(self.token)
            self.assertEqual(result["result_kind"], "noop")
            run_input.assert_called_once()

        after_evaluation = self.service._pending_intent_candidate_pool(
            memory_set_id=memory_set_id, current_time=started_at,
        )[0]
        self.assertEqual(after_evaluation["consecutive_evaluation_count"], 0)
        self.assertEqual(after_evaluation["not_before"], "2026-11-23T12:05:00+09:00")
        self.assertEqual(after_evaluation["cooldown_until"], "2026-11-23T12:05:00+09:00")

    def test_api_wake_keeps_background_thinking_interval(self) -> None:
        interval_started_at = self.service._wake_runtime_state["interval_started_at"]

        def run_wake(**kwargs):
            return (
                self.service._noop_pipeline(
                    state=kwargs["state"],
                    started_at=kwargs["started_at"],
                    reason_summary="判断を見送る。",
                ),
                "API 起床。",
                kwargs["client_context"],
            )

        with patch.object(self.service, "_run_wake_pipeline", side_effect=run_wake):
            result = self.service.trigger_wake(self.token, {})

        self.assertEqual(result["result_kind"], "noop")
        self.assertIsNone(self.service._wake_runtime_state["last_wake_at"])
        self.assertEqual(self.service._wake_runtime_state["interval_started_at"], interval_started_at)


if __name__ == "__main__":
    unittest.main()
