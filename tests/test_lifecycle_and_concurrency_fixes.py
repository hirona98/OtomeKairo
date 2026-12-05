from __future__ import annotations

import gc
import http.client
import json
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from otomekairo.audio.runtime import AUDIO_FORMAT, FRAME_BYTES
from otomekairo.http_server import OtomeKairoHttpServer
from otomekairo.log_stream import LogStreamRegistry
from otomekairo.service.app import OtomeKairoService
from otomekairo.service.capability import CapabilityDispatchError
from otomekairo.service.common import ServiceError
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


def _camera_ptz_result() -> dict:
    return {
        "status": "completed",
        "operation": "move_left",
        "amount": "small",
        "client_context": {
            "vision_source_id": "vision_source:cam-1",
            "source_kind": "camera",
            "source_label": "Cam 1",
        },
        "error": None,
    }


@pytest.mark.parametrize("sent", [True, False])
def test_capability_result_wins_over_prune_and_send_failure(tmp_path, sent) -> None:
    service = OtomeKairoService(tmp_path)
    state = service.store.read_state()
    now = "2026-11-22T12:00:00+09:00"
    service._now_iso = lambda: now

    def send_and_immediately_reply(client_id: str, event: dict) -> bool:
        request_id = event["data"]["request_id"]
        result = service._accept_capability_result(
            capability_id="camera.ptz",
            request_id=request_id,
            client_id=client_id,
            result_payload=_camera_ptz_result(),
            current_time=now,
        )
        assert result is not None
        service._prune_pending_capability_requests(current_time="2026-11-22T12:05:00+09:00")
        assert service._accept_capability_result(
            capability_id="camera.ptz", request_id=request_id, client_id=client_id,
            result_payload=_camera_ptz_result(), current_time=now,
        ) is None
        return sent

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
    assert runtime_entry.get("unavailable_reason") is None


@pytest.mark.parametrize("sent", [True, False])
def test_capability_prune_and_sync_wait_do_not_double_timeout(tmp_path, sent) -> None:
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

    def send_and_prune(client_id: str, event: dict) -> bool:
        service._prune_pending_capability_requests(current_time=expired_at)
        assert service._accept_capability_result(
            capability_id="camera.ptz", request_id=event["data"]["request_id"], client_id=client_id,
            result_payload=_camera_ptz_result(), current_time=expired_at,
        ) is None
        return sent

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
    assert exc_info.value.ongoing_action_transition_summary["reason_code"] == "request_timeout"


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

    send_started = threading.Event()
    release_send = threading.Event()

    def blocked_send(_event_type, _payload) -> int:
        assert not runtime._lock._is_owned()
        send_started.set()
        assert release_send.wait(timeout=3)
        return 1

    service._event_stream_registry.send_to_subscribers = blocked_send

    class _DummySegmenter:
        def feed_frame(self, _pcm16le: bytes):
            return SimpleNamespace(vad_probability=0.1, vad_speaking=False, dbfs=-40.0, utterances=[object()])

    dummy_connection = SimpleNamespace(
        client_id="client:mic",
        lease_generation=1,
        started_generation=1,
        endpoint_source="local_microphone",
        device=None,
        last_heartbeat_at=None,
    )
    with runtime._condition:
        runtime._active_connection = dummy_connection
        runtime._paused_reason = None
        runtime._segmenter = _DummySegmenter()
        runtime._last_metric_publish_monotonic = 0.0

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                pool.submit(runtime._handle_binary, dummy_connection, bytes(FRAME_BYTES)).result(timeout=2)
                assert send_started.wait(timeout=2)
                pool.submit(runtime._handle_binary, dummy_connection, bytes(FRAME_BYTES)).result(timeout=2)
                assert len(runtime._waiting) == 2
                assert read_count == 2
            finally:
                release_send.set()
                with runtime._condition:
                    runtime._active_connection = None
    finally:
        runtime.close()


def test_audio_control_delivery_preserves_order_without_blocking_pcm(tmp_path) -> None:
    service = OtomeKairoService(tmp_path)
    runtime = service._audio_runtime
    device = {"host_api": "ALSA", "name": "Fixture mic"}
    runtime._available = True
    runtime._settings["microphone_settings"]["input_source"] = "local_microphone"
    runtime._settings["microphone_settings"]["local_input_device"] = device
    runtime._settings["stt"].update(enabled=True, api_key="fixture")
    start_requested = threading.Event()
    heartbeat_requested = threading.Event()
    release_start = threading.Event()
    release_heartbeat = threading.Event()
    stopped = threading.Event()
    messages: list[tuple[str, str]] = []

    def record(source: str, payload: dict) -> None:
        message_type = payload["type"]
        if source == "old" and message_type == "audio_started":
            start_requested.set()
            assert release_start.wait(timeout=3)
        if message_type == "audio_heartbeat_ack":
            heartbeat_requested.set()
            assert release_heartbeat.wait(timeout=3)
        messages.append((source, message_type))
        if message_type == "audio_stopped":
            stopped.set()

    sockets = [Mock(), Mock()]
    sockets[0].send_json.side_effect = lambda payload: record("old", payload)
    sockets[1].send_json.side_effect = lambda payload: record("new", payload)
    session_ids = [runtime.register_connection(ws, endpoint_source="local_microphone") for ws in sockets]
    old, new = [runtime._connections[session_id] for session_id in session_ids]
    start_payload = {
        "type": "audio_start", "protocol_version": "2", "client_id": "client:mic",
        "input_source": "local_microphone", "input_session_id": None,
        "format": AUDIO_FORMAT, "device": device, "capture_settings": {"source_sample_rate": 16000},
    }
    segmenter = Mock()
    segmenter.feed_frame.return_value = SimpleNamespace(
        vad_probability=0.1, vad_speaking=False, dbfs=-40.0, utterances=[],
    )
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                started = pool.submit(runtime._handle_audio_start, old, start_payload)
                assert start_requested.wait(timeout=2)
                with pytest.raises(ServiceError, match="before audio_started"):
                    pool.submit(runtime._handle_binary, old, bytes(FRAME_BYTES)).result(timeout=1)
                release_start.set()
                started.result(timeout=2)
                with runtime._condition:
                    runtime._segmenter = segmenter
                    generation = old.lease_generation
                runtime._handle_heartbeat(old, {"type": "audio_heartbeat", "lease_generation": generation})
                assert heartbeat_requested.wait(timeout=2)
                pool.submit(runtime._handle_binary, old, bytes(FRAME_BYTES)).result(timeout=1)
                segmenter.feed_frame.assert_called_once_with(bytes(FRAME_BYTES))
                with runtime._condition:
                    runtime._set_paused_locked("queue_full")
                    runtime._refresh_pause_state_locked()
                    runtime._revoke_active_locked("source_switched")
                switched = pool.submit(runtime._handle_audio_start, new, start_payload)
                release_heartbeat.set()
                switched.result(timeout=2)
                runtime._handle_audio_stop(new, {"type": "audio_stop", "lease_generation": new.lease_generation})
                assert stopped.wait(timeout=2)
            finally:
                release_start.set()
                release_heartbeat.set()
        assert messages == [
            ("old", "audio_started"),
            ("old", "audio_heartbeat_ack"),
            ("old", "audio_paused"),
            ("old", "audio_resumed"),
            ("old", "audio_paused"),
            ("new", "audio_started"),
            ("new", "audio_stopped"),
        ]
    finally:
        runtime.close()


@pytest.mark.parametrize("path", ["/api/config/editor-state", "/ui/api/config/editor-state"])
def test_editor_state_rejects_removing_a_busy_memory_set(tmp_path, path) -> None:
    service = OtomeKairoService(tmp_path)
    token = service.acquire_console_access_token()["console_access_token"]
    editor = service.get_editor_state(token)
    memory_set_id = "memory_set:other"
    editor["memory_sets"].append({
        **editor["memory_sets"][0], "memory_set_id": memory_set_id, "display_name": "Other",
    })
    saved = service.replace_editor_state(token, editor)
    proposed = deepcopy(saved)
    proposed["memory_sets"].pop()
    proposed["personas"][0]["display_name"] = "changed"
    job = {
        "cycle_id": "cycle:editor-test", "memory_set_id": memory_set_id,
        "queued_at": "2026-11-22T12:00:00+09:00", "result_status": "running",
    }

    def put() -> tuple[int, dict]:
        client = http.client.HTTPConnection(*server.server_address, timeout=3)
        try:
            client.request("PUT", path, json.dumps(proposed), {
                "Authorization": f"Bearer {token}", "Content-Type": "application/json",
            })
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    with OtomeKairoHttpServer(("127.0.0.1", 0), service) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            service._memory_set_work_counts[memory_set_id] = 1
            status, body = put()
            assert status == 409
            assert body["error"]["code"] == "memory_set_in_use"
            assert service.get_editor_state(token) == saved

            del service._memory_set_work_counts[memory_set_id]
            service.store.upsert_memory_postprocess_job(job=job)
            status, body = put()
            assert status == 409
            assert body["error"]["code"] == "memory_set_in_use"
            assert service.get_editor_state(token) == saved

            service.store.upsert_memory_postprocess_job(job={**job, "result_status": "succeeded"})
            status, body = put()
            assert status == 200, body
            assert service.get_editor_state(token)["personas"][0]["display_name"] == "changed"
            assert memory_set_id not in service.store.read_state()["memory_sets"]
        finally:
            server.shutdown()
            thread.join(timeout=3)
            service.close_audio_runtime()
