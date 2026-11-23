from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_for_requests
import http.client
import json
from queue import Queue
import threading
from unittest.mock import patch

import pytest

from otomekairo.http_server import OtomeKairoHttpServer
from otomekairo.service.app import OtomeKairoService
from otomekairo.service.capability import CapabilityDispatchError, CapabilityUnavailableError


START = "2026-11-02T12:00:00+09:00"
CAPTURED = "2026-11-02T12:00:01.1234567+09:00"
RECEIVED = "2026-11-02T12:00:02+09:00"
IMAGE = "data:image/png;base64,YWJj"


class CaptureSocket:
    def __init__(self):
        self.requests = Queue()

    def send_json(self, payload):
        self.requests.put(payload)

    def close(self):
        pass


@pytest.fixture
def transport(tmp_path):
    service = OtomeKairoService(tmp_path)
    token = service.acquire_console_access_token()["console_access_token"]
    state = service.store.read_state()
    state["camera_sources"] = {"vision_source:camera": {
        "vision_source_id": "vision_source:camera", "enabled": True,
    }}
    service.store.write_state(state)
    sources = {}
    for kind in ("desktop", "camera"):
        socket = CaptureSocket()
        session = service._event_stream_registry.add_connection(socket)
        service._event_stream_registry.register_hello(
            session, client_id=kind, client_kind="capability_connector",
            capabilities={"vision.capture": "1"}, rejected_bindings=[],
            vision_sources=[{"vision_source_id": f"vision_source:{kind}",
                             "capability_id": "vision.capture", "kind": kind, "label": kind}],
        )
        sources[kind] = socket
    service._now_iso = lambda: RECEIVED
    server = OtomeKairoHttpServer(("127.0.0.1", 0), service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield service, token, server, sources
    server.shutdown()
    thread.join(timeout=5)
    server.server_close()


def dispatch(service, kind, *, wait=True):
    return service._dispatch_capability_request(
        memory_set_id=service.store.read_state()["selected_memory_set_id"],
        capability_id="vision.capture",
        input_payload={"vision_source_id": f"vision_source:{kind}", "mode": "still"},
        current_time=START, goal_summary="取得経路の検証", wait_for_response=wait,
        component="Test", track_ongoing_action=False,
    )


def post_result(server, token, event, kind, result):
    connection = http.client.HTTPConnection(*server.server_address, timeout=5)
    try:
        connection.request("POST", "/api/capability/result", json.dumps({
            "request_id": event["data"]["request_id"], "capability_id": "vision.capture",
            "client_id": kind, "result": {
                **result, "client_context": {"vision_source_id": f"vision_source:{kind}",
                                             "source_kind": kind, "source_label": kind},
            },
        }), {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def vision_inspection(service, token):
    return next(
        item for item in service.get_capability_inspection(token)["capabilities"]
        if item["capability_id"] == "vision.capture"
    )


def wake_observation(source_id, observation_id):
    return {
        "observation_id": observation_id,
        "capability_id": "vision.capture",
        "enabled": True,
        "input": {"vision_source_id": source_id, "mode": "still"},
    }


def test_parallel_wake_captures_wait_independently_and_keep_definition_order(transport):
    service, token, server, sources = transport
    state = service.store.read_state()
    state["camera_sources"]["vision_source:camera"]["place_ref"] = None
    state["wake_policy"]["observations"] = [wake_observation("vision_source:desktop", "wake_observation:desktop")]
    acquisition = service._new_observation_acquisition(state)
    camera_finished = threading.Event()
    run_observation = service._run_wake_policy_observation

    def observe(**kwargs):
        result = run_observation(**kwargs)
        if kwargs["observation"]["input"]["vision_source_id"] == "vision_source:camera":
            camera_finished.set()
        return result

    try:
        with (
            patch.object(service, "_run_wake_policy_observation", side_effect=observe),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            waiting = executor.submit(
                service._run_wake_policy_observations, acquisition=acquisition, state=state,
                started_at=START, client_context={}, cycle_id=None, for_background_thinking=False,
            )
            desktop = sources["desktop"].requests.get(timeout=5)
            camera = sources["camera"].requests.get(timeout=5)
            inspection = vision_inspection(service, token)
            assert not inspection["available"]
            assert inspection["state"]["busy"]
            assert inspection["state"]["busy_request_id"] is None
            assert inspection["state"]["busy_action_id"] is None
            assert {s["unavailable_reason"] for s in inspection["vision_sources"]} == {"busy"}

            result = {"images": [IMAGE], "captured_at": CAPTURED}
            assert post_result(server, token, camera, "camera", result)[0] == 200
            assert camera_finished.wait(timeout=5)
            assert not waiting.done()
            inspection = vision_inspection(service, token)
            assert inspection["available"]
            assert inspection["state"]["busy_request_id"] == desktop["data"]["request_id"]
            assert post_result(server, token, desktop, "desktop", result)[0] == 200
            summaries = waiting.result(timeout=5)["wake_observations"]

        expected_order = ["vision_source:desktop", "vision_source:camera"]
        assert [item["vision_source_id"] for item in summaries] == expected_order
        assert [item.source_ref for item in acquisition.images] == expected_order
        assert not vision_inspection(service, token)["state"]["busy"]
    finally:
        acquisition.close()


def test_concurrent_requests_to_same_source_send_only_once(transport):
    service, token, server, sources = transport
    barrier = threading.Barrier(2, timeout=5)
    select_target = service._select_capability_target

    def resolve(**kwargs):
        target = select_target(**kwargs)
        barrier.wait()
        return target

    with (
        patch.object(service, "_select_capability_target", side_effect=resolve),
        ThreadPoolExecutor(max_workers=2) as executor,
    ):
        requests = [executor.submit(dispatch, service, "desktop") for _ in range(2)]
        event = sources["desktop"].requests.get(timeout=5)
        try:
            done, pending = wait_for_requests(requests, timeout=5, return_when=FIRST_COMPLETED)
            assert len(done) == len(pending) == 1
            with pytest.raises(CapabilityUnavailableError) as rejected:
                done.pop().result()
            assert rejected.value.reason_code == "busy"
            assert sources["desktop"].requests.empty()
            inspection = vision_inspection(service, token)
            by_source = {item["kind"]: item for item in inspection["vision_sources"]}
            assert inspection["available"]
            assert by_source["desktop"]["unavailable_reason"] == "busy"
            assert by_source["camera"]["available"]
        finally:
            assert post_result(server, token, event, "desktop", {"images": [IMAGE], "captured_at": CAPTURED})[0] == 200
        assert pending.pop().result(timeout=5)["request_id"] == event["data"]["request_id"]


def test_wake_observations_resolving_to_same_source_run_serially(transport):
    service, token, server, sources = transport
    state = service.store.read_state()
    state["camera_sources"] = {}
    state["wake_policy"]["observations"] = [
        wake_observation("vision_source:old:desktop", "wake_observation:first"),
        wake_observation("vision_source:desktop", "wake_observation:second"),
    ]
    acquisition = service._new_observation_acquisition(state)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            waiting = executor.submit(
                service._run_wake_policy_observations, acquisition=acquisition, state=state,
                started_at=START, client_context={}, cycle_id=None, for_background_thinking=False,
            )
            sent_ids = []
            for _ in range(2):
                event = sources["desktop"].requests.get(timeout=5)
                sent_ids.append(event["data"]["request_id"])
                assert post_result(
                    server, token, event, "desktop", {"images": [IMAGE], "captured_at": CAPTURED},
                )[0] == 200
            summaries = waiting.result(timeout=5)["wake_observations"]
        assert [item["observation_id"] for item in summaries] == ["wake_observation:first", "wake_observation:second"]
        assert [item["request_id"] for item in summaries] == sent_ids
        assert len(acquisition.images) == 2
    finally:
        acquisition.close()


@pytest.mark.parametrize("kind", ["desktop", "camera"])
@pytest.mark.parametrize("result", [
    {"images": [IMAGE], "captured_at": CAPTURED},
    {"images": [], "captured_at": None, "error": "capture skipped (idle)"},
    {"images": [], "captured_at": None, "error": "capture failed"},
])
def test_capture_result_http_response_releases_waiting_request(transport, kind, result):
    service, token, server, sources = transport
    with ThreadPoolExecutor(max_workers=1) as executor:
        waiting = executor.submit(dispatch, service, kind)
        event = sources[kind].requests.get(timeout=5)
        status, body = post_result(server, token, event, kind, result)
        assert status == 200, body
        accepted = waiting.result(timeout=5)
    assert accepted["images"] == result["images"]
    assert accepted["captured_at"] == ("2026-11-02T12:00:01.123456+09:00" if result["images"] else None)
    assert not vision_inspection(service, token)["state"]["busy"]


@pytest.mark.parametrize("invalid", [
    {"images": []},
    {"images": [IMAGE], "captured_at": None},
    {"images": [IMAGE], "captured_at": "2026-11-02T11:58:59.999999+09:00"},
    {"images": [IMAGE], "captured_at": "2026-11-02T12:01:02.000001+09:00"},
    {"images": [], "captured_at": CAPTURED},
])
def test_invalid_capture_time_returns_400_and_request_accepts_corrected_result(transport, invalid):
    service, token, server, sources = transport
    with ThreadPoolExecutor(max_workers=1) as executor:
        waiting = executor.submit(dispatch, service, "desktop")
        event = sources["desktop"].requests.get(timeout=5)
        try:
            status, body = post_result(server, token, event, "desktop", invalid)
            assert status == 400, body
            assert body["error"]["code"] == "invalid_capture_time"
            assert not waiting.done()
        finally:
            post_result(server, token, event, "desktop", {"images": [IMAGE], "captured_at": CAPTURED})
        assert waiting.result(timeout=5)["images"] == [IMAGE]


@pytest.mark.parametrize("kind", ["desktop", "camera"])
@pytest.mark.parametrize("captured", [
    "2026-11-02T11:59:00+09:00",  # 要求開始の60秒前を含む。
    "2026-11-02T11:59:59+09:00",
    "2026-11-02T12:00:03+09:00",
    "2026-11-02T12:01:02+09:00",  # 受信の60秒後を含む。
])
def test_capture_clock_skew_within_one_minute_reaches_observation_snapshot(transport, kind, captured):
    service, token, server, sources = transport
    with ThreadPoolExecutor(max_workers=1) as executor:
        waiting = executor.submit(dispatch, service, kind)
        event = sources[kind].requests.get(timeout=5)
        status, body = post_result(server, token, event, kind, {"images": [IMAGE], "captured_at": captured})
        assert status == 200, body
        result = waiting.result(timeout=5)
    state = service.store.read_state()
    state["camera_sources"]["vision_source:camera"]["place_ref"] = None
    acquisition = service._new_observation_acquisition(state)
    try:
        service._collect_capture_images(
            state=state, acquisition=acquisition, capability_response=result, received_at=RECEIVED, target={},
        )
        context = acquisition.freeze(snapshot_at=RECEIVED, sensor_observations=(), sensor_reports=())
        assert len(context.observations) == 1
        assert context.observations[0].observed_at == result["captured_at"]
        assert len([part for part in context.image_parts() if part["type"] == "image_url"]) == 1
        assert context.snapshot.source_reports == ()
        payload = context.to_prompt_payload()["surroundings"]["observations"][0]
        assert not payload["age_text"].startswith("-")
        if captured > RECEIVED:
            assert "時計" in payload["age_text"]
    finally:
        acquisition.close()


@pytest.mark.parametrize("failure", ["dispatch", "timeout", "expired"])
def test_desktop_failure_does_not_block_camera_and_cooldown_expires(transport, failure):
    service, token, _, _ = transport
    camera = dispatch(service, "camera", wait=False)["request_record"]
    with patch.object(service, "_now_iso", return_value=START):
        if failure == "dispatch":
            with patch.object(service._event_stream_registry, "send_to_client", return_value=False):
                with pytest.raises(CapabilityDispatchError):
                    dispatch(service, "desktop", wait=False)
        elif failure == "timeout":
            with patch.object(threading.Event, "wait", return_value=False):
                with pytest.raises(CapabilityDispatchError):
                    dispatch(service, "desktop")
        else:
            record = dispatch(service, "desktop", wait=False)["request_record"]
            record["expires_at"] = START
            service._prune_pending_capability_requests(current_time=START)
        capability = vision_inspection(service, token)
    by_source = {s["kind"]: s for s in capability["vision_sources"]}
    assert not capability["available"]
    assert by_source["desktop"]["available"] is False
    assert by_source["desktop"]["unavailable_reason"] == ("dispatch_failed" if failure == "dispatch" else "request_timeout")
    assert by_source["camera"]["unavailable_reason"] == "busy"
    assert capability["state"]["busy_request_id"] == camera["request_id"]
    result = service._accept_capability_result(
        capability_id="vision.capture", request_id=camera["request_id"], client_id="camera",
        result_payload={
            "images": [IMAGE], "captured_at": CAPTURED,
            "client_context": {
                "vision_source_id": "vision_source:camera", "source_kind": "camera", "source_label": "camera",
            },
        },
        current_time=RECEIVED,
    )
    assert result["images"] == [IMAGE]
    assert vision_inspection(service, token)["available"]
    assert service._vision_source_runtime_unavailable_reason(
        vision_source_id="vision_source:desktop", current_time="2026-11-02T12:00:31+09:00",
    ) is None
