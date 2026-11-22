from __future__ import annotations

import gc
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from otomekairo.audio.runtime import AudioRuntime, FRAME_BYTES
from otomekairo.log_stream import LogStreamRegistry
from otomekairo.service.app import OtomeKairoService
from otomekairo.service.capability import CapabilityDispatchError
from otomekairo.store.file_store import FileStore


def test_log_stream_registry_close_all_closes_all_sessions() -> None:
    registry = LogStreamRegistry()
    ws1 = Mock()
    ws2 = Mock()
    registry.add_connection(ws1)
    registry.add_connection(ws2)

    registry.close_all()

    ws1.close.assert_called_once_with()
    ws2.close.assert_called_once_with()
    registry.append_logs([{"ts": "2026-11-22T00:00:00+09:00", "level": "INFO", "logger": "Test", "msg": "after"}])
    ws1.send_text.assert_not_called()
    ws2.send_text.assert_not_called()


def test_capability_busy_is_not_wedged_when_result_arrives_during_send(tmp_path) -> None:
    service = OtomeKairoService(tmp_path)
    state = service.store.read_state()
    now = "2026-11-22T12:00:00+09:00"
    service._now_iso = lambda: now

    def send_and_immediately_reply(client_id: str, event: dict) -> bool:
        request_id = event["data"]["request_id"]
        service._accept_capability_result(
            capability_id="camera.ptz",
            request_id=request_id,
            client_id=client_id,
            result_payload={
                "status": "completed",
                "operation": "move_left",
                "amount": "small",
                "client_context": {
                    "vision_source_id": "vision_source:cam-1",
                    "source_kind": "camera",
                    "source_label": "Cam 1",
                },
                "error": None,
            },
            current_time=now,
        )
        return True

    service._event_stream_registry = SimpleNamespace(send_to_client=send_and_immediately_reply)
    service._select_capability_target = lambda **_: {
        "target_client_id": "client:cam",
        "capability_version": "1",
        "vision_source": {
            "vision_source_id": "vision_source:cam-1",
            "kind": "camera",
            "label": "Cam 1",
            "source_owner": "self",
        },
    }

    result = service._dispatch_capability_request(
        memory_set_id=state["selected_memory_set_id"],
        capability_id="camera.ptz",
        input_payload={"vision_source_id": "vision_source:cam-1", "operation": "move_left", "amount": "small"},
        current_time=now,
        goal_summary="look left",
        wait_for_response=True,
        component="Test",
    )

    assert result["status"] == "completed"
    runtime_entry = service._capability_runtime_state.get("camera.ptz") or {}
    assert runtime_entry.get("busy_request_id") is None


def test_capability_prune_and_sync_wait_do_not_double_timeout(tmp_path) -> None:
    service = OtomeKairoService(tmp_path)
    state = service.store.read_state()
    created_at = "2026-11-22T12:00:00+09:00"
    expired_at = "2026-11-22T12:05:00+09:00"
    service._now_iso = lambda: created_at

    finish_calls: list[str] = []
    original_finish = service._finish_capability_ongoing_action

    def counted_finish(**kwargs):
        finish_calls.append(kwargs["request_record"]["request_id"])
        return original_finish(**kwargs)

    service._finish_capability_ongoing_action = counted_finish

    def send_and_prune(_client_id: str, _event: dict) -> bool:
        service._prune_pending_capability_requests(current_time=expired_at)
        return True

    service._event_stream_registry = SimpleNamespace(send_to_client=send_and_prune)
    service._select_capability_target = lambda **_: {
        "target_client_id": "client:cam",
        "capability_version": "1",
        "vision_source": {
            "vision_source_id": "vision_source:cam-1",
            "kind": "camera",
            "label": "Cam 1",
            "source_owner": "self",
        },
    }

    with pytest.raises(CapabilityDispatchError) as exc_info:
        service._dispatch_capability_request(
            memory_set_id=state["selected_memory_set_id"],
            capability_id="camera.ptz",
            input_payload={"vision_source_id": "vision_source:cam-1", "operation": "move_left", "amount": "small"},
            current_time=created_at,
            goal_summary="look left",
            wait_for_response=True,
            component="Test",
        )

    assert len(finish_calls) == 1
    assert exc_info.value.ongoing_action_transition_summary is not None


def test_autonomous_run_control_api_serializes_with_execution_lock_and_reclaims_locks(tmp_path) -> None:
    service = OtomeKairoService(tmp_path)
    token = service.acquire_console_access_token()["console_access_token"]
    state = service.store.read_state()
    now = "2026-11-22T12:00:00+09:00"
    service._now_iso = lambda: now
    run_id = "autonomous_run:lock-test"
    service.store.upsert_autonomous_run(
        autonomous_run={
            "run_id": run_id,
            "memory_set_id": state["selected_memory_set_id"],
            "status": "active",
            "objective_summary": "test",
            "created_at": now,
            "updated_at": now,
            "next_run_at": now,
            "step_count": 0,
            "consecutive_step_count": 0,
            "history_summary": "",
        }
    )

    lock = service._autonomous_run_execution_lock(run_id)
    assert isinstance(service._autonomous_run_execution_locks, weakref.WeakValueDictionary)
    lock.acquire()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(service.pause_autonomous_run_api, token, run_id)
            assert not future.done()
            lock.release()
            response = future.result(timeout=3)
            assert response["autonomous_run"]["status"] == "paused"
    finally:
        if lock._is_owned():
            lock.release()

    del lock
    gc.collect()
    assert run_id not in service._autonomous_run_execution_locks


def test_memory_postprocess_job_registers_memory_set_work_count(tmp_path) -> None:
    service = OtomeKairoService.__new__(OtomeKairoService)
    service.store = FileStore(tmp_path)
    service._config_update_lock = threading.RLock()
    service._memory_set_work_counts = {}
    service._runtime_state_lock = threading.RLock()
    service._memory_postprocess_runtime_state = {"current_cycle_id": None}
    stamp = "2026-11-22T12:00:00+09:00"
    service._now_iso = lambda: stamp
    state = service.store.read_state()
    memory_set_id = state["selected_memory_set_id"]
    observed_counts: list[int] = []

    def run_postprocess_job(*, job):
        with service._config_update_lock:
            observed_counts.append(service._memory_set_work_counts.get(memory_set_id, 0))
        return {
            key: {"result_status": "succeeded"}
            for key in (
                "vector_index_sync",
                "relation_index_sync",
                "correction_reconciliation",
                "reflective_consolidation",
            )
        }

    service.memory = SimpleNamespace(run_postprocess_job=run_postprocess_job)
    job = {
        "cycle_id": "cycle:guard-test",
        "memory_set_id": memory_set_id,
        "queued_at": stamp,
        "result_status": "queued",
    }
    service.store.upsert_memory_postprocess_job(job=job)

    service._run_memory_postprocess_job(job)

    assert observed_counts == [1]
    assert service._memory_set_work_counts == {}


def test_audio_runtime_snapshot_reads_store_once_and_binary_publishes_outside_lock(tmp_path) -> None:
    service = OtomeKairoService(tmp_path)
    runtime = service._audio_runtime
    read_count = 0
    original_read_state = service.store.read_state

    def counted_read_state():
        nonlocal read_count
        read_count += 1
        return original_read_state()

    service.store.read_state = counted_read_state
    runtime.snapshot()
    assert read_count == 1

    lock_held_during_publish: list[bool] = []
    original_publish = runtime._publish_state

    def spy_publish(*, force: bool) -> None:
        lock_held_during_publish.append(runtime._lock._is_owned())
        original_publish(force=force)

    runtime._publish_state = spy_publish

    class _DummySegmenter:
        def feed_frame(self, _pcm16le: bytes):
            return SimpleNamespace(vad_probability=0.1, vad_speaking=False, dbfs=-40.0, utterances=[])

    dummy_connection = SimpleNamespace(
        client_id="client:mic",
        lease_generation=1,
        endpoint_source="local_microphone",
        device=None,
        last_heartbeat_at=None,
    )
    with runtime._condition:
        runtime._active_connection = dummy_connection
        runtime._paused_reason = None
        runtime._segmenter = _DummySegmenter()
        runtime._last_metric_publish_monotonic = 0.0

    runtime._handle_binary(dummy_connection, b"\x00" * FRAME_BYTES)

    assert lock_held_during_publish == [False]
