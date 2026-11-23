from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from otomekairo.observations.acquisition import ObservationAcquisition
from otomekairo.service.app import OtomeKairoService
from otomekairo.service.cycle_coordinator import CycleCoordinator


class CycleCoordinatorTests(unittest.TestCase):
    def test_background_cycle_is_skipped_while_foreground_is_active_or_waiting(self) -> None:
        coordinator = CycleCoordinator()
        second_entered = threading.Event()
        release_second = threading.Event()

        coordinator.enter_foreground()
        self.assertFalse(coordinator.has_foreground_waiters())

        def second_foreground() -> None:
            coordinator.enter_foreground()
            second_entered.set()
            release_second.wait(timeout=1)
            coordinator.leave_foreground()

        thread = threading.Thread(target=second_foreground)
        thread.start()
        deadline = time.monotonic() + 1
        while coordinator.snapshot()["foreground_waiters"] != 1 and time.monotonic() < deadline:
            time.sleep(0.005)

        self.assertEqual(coordinator.snapshot()["foreground_waiters"], 1)
        self.assertTrue(coordinator.has_foreground_waiters())
        self.assertFalse(coordinator.try_enter_background())

        coordinator.leave_foreground()
        self.assertTrue(second_entered.wait(timeout=1))
        self.assertFalse(coordinator.has_foreground_waiters())
        self.assertFalse(coordinator.try_enter_background())

        release_second.set()
        thread.join(timeout=1)
        self.assertFalse(thread.is_alive())
        self.assertTrue(coordinator.try_enter_background())
        coordinator.leave_background()

    def test_background_thinking_preempts_cooperatively_without_consuming_interval(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = OtomeKairoService(Path(temp_dir))
            state = service.store.read_state()
            state["wake_policy"] = {
                "mode": "interval",
                "interval_seconds": 300,
                "observations": [],
            }
            service._wake_runtime_state["last_wake_at"] = None

            with (
                patch.object(service._cycle_coordinator, "has_foreground_waiters", return_value=True),
                patch.object(service, "_interpret_observation_inputs") as interpret_mock,
                patch.object(service, "_run_input_pipeline") as pipeline_mock,
            ):
                acquisition = ObservationAcquisition(
                    state["selected_memory_set_id"],
                    300,
                    service.store.allocate_id,
                )
                try:
                    pipeline, _input_text, _ctx = service._run_wake_pipeline(
                        acquisition=acquisition,
                        state=state,
                        started_at="2026-11-23T12:00:00+09:00",
                        trigger_kind="background_thinking",
                        client_context={"source": "background_thinking_scheduler"},
                        interaction_context=None,
                        recent_turns=[],
                        selected_candidate=None,
                        pending_intent_selection=None,
                        cycle_id="cycle:preempt-test",
                        observation_summary=None,
                        bypass_schedule=True,
                        wake_message=None,
                    )
                finally:
                    acquisition.close()

            self.assertEqual(pipeline["decision"]["kind"], "noop")
            self.assertIn("定期思考を中断", pipeline["decision"]["reason_summary"])
            self.assertIsNone(service._wake_runtime_state["last_wake_at"])
            interpret_mock.assert_not_called()
            pipeline_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
