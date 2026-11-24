from __future__ import annotations

import base64
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
_TAPO_SRC = str(REPO_ROOT / "connectors" / "tapo_c220" / "src")
if _TAPO_SRC not in sys.path:
    sys.path.insert(0, _TAPO_SRC)

from otomekairo_tapo_c220_connector import capture as tapo_capture  # noqa: E402
from otomekairo_tapo_c220_connector.app import TapoC220Connector  # noqa: E402
from otomekairo_tapo_c220_connector.capture import CaptureError, RtspStillCapture  # noqa: E402
from otomekairo_tapo_c220_connector.config import (  # noqa: E402
    AppConfig,
    CameraConfig,
    ConnectorConfig,
    DEFAULT_OPERATION_VECTORS,
    ServerConfig,
)


class _FakeFrame:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def copy(self) -> "_FakeFrame":
        return _FakeFrame(self.payload)


class _FakeEncoded:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def tobytes(self) -> bytes:
        return self._payload


class _FakeVideoCapture:
    def __init__(self, read_fn) -> None:
        self._read_fn = read_fn
        self.opened = True
        self.released = False
        self.props: dict[int, int] = {}

    def isOpened(self) -> bool:
        return self.opened

    def set(self, prop: int, value: int) -> bool:
        self.props[prop] = value
        return True

    def read(self):
        return self._read_fn()

    def release(self) -> None:
        self.released = True


class _FakeCv2:
    CAP_FFMPEG = 1900
    CAP_PROP_BUFFERSIZE = 38
    CAP_PROP_OPEN_TIMEOUT_MSEC = 53
    CAP_PROP_READ_TIMEOUT_MSEC = 54
    IMWRITE_JPEG_QUALITY = 1

    def __init__(self, factory) -> None:
        self._factory = factory
        self.open_count = 0
        self.captures: list[_FakeVideoCapture] = []
        self.open_params: list[int] | None = None

    def VideoCapture(
        self, _url: str, _backend: int, params: list[int] | None = None
    ) -> _FakeVideoCapture:
        self.open_params = params
        self.open_count += 1
        cap = self._factory(self.open_count)
        self.captures.append(cap)
        return cap

    def imencode(self, _ext: str, frame: _FakeFrame, _params: list[int]):
        return True, _FakeEncoded(frame.payload)


def _camera_config() -> CameraConfig:
    return CameraConfig(
        host="127.0.0.1",
        camera_username="test-user",
        camera_password="test-password",
        onvif_port=2020,
        rtsp_port=554,
        rtsp_path="stream1",
        rtsp_transport="tcp",
        rtsp_open_timeout_seconds=2.0,
        jpeg_quality=85,
        small_move_seconds=0.35,
        medium_move_seconds=0.75,
        operation_vectors=dict(DEFAULT_OPERATION_VECTORS),
    )


def _app_config() -> AppConfig:
    return AppConfig(
        server=ServerConfig(
            base_url="https://127.0.0.1:55601",
            access_token="fixture-token",
            tls_verify=False,
            request_timeout_seconds=5.0,
            reconnect_delay_seconds=1.0,
        ),
        connector=ConnectorConfig(
            client_id="tapo-c220-test",
            vision_source_id="vision_source:C220",
            label="C220",
            aliases=["C220"],
            default_for=["camera"],
        ),
        camera=_camera_config(),
    )


class TapoCaptureResidentStreamTests(unittest.TestCase):
    def test_resident_stream_returns_fresh_frame_without_reopening_rtsp(self) -> None:
        stop_reads = threading.Event()
        frame_seq = [0]

        def read_fn():
            if stop_reads.is_set():
                return False, None
            frame_seq[0] += 1
            time.sleep(0.01)
            return True, _FakeFrame(f"jpeg-{frame_seq[0]}".encode("ascii"))

        fake_cv2 = _FakeCv2(lambda _n: _FakeVideoCapture(read_fn))
        capture = RtspStillCapture(_camera_config(), max_frame_age_seconds=1.5)
        with patch.object(RtspStillCapture, "_import_cv2", return_value=fake_cv2):
            capture.start()
            try:
                uri1, captured_at1 = capture.capture_frame(timeout_seconds=1.0)
                uri2, captured_at2 = capture.capture_frame(timeout_seconds=1.0)
            finally:
                stop_reads.set()
                capture.close()

        self.assertTrue(uri1.startswith("data:image/jpeg;base64,"))
        self.assertTrue(uri2.startswith("data:image/jpeg;base64,"))
        self.assertIn("T", captured_at1)
        self.assertIn("T", captured_at2)
        self.assertEqual(fake_cv2.open_count, 1)
        self.assertEqual(fake_cv2.captures[0].props.get(_FakeCv2.CAP_PROP_BUFFERSIZE), 1)
        self.assertEqual(
            fake_cv2.open_params,
            [_FakeCv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 2000, _FakeCv2.CAP_PROP_READ_TIMEOUT_MSEC, 2000],
        )

    def test_single_shot_capture_is_available_for_device_check(self) -> None:
        fake_cv2 = _FakeCv2(lambda _n: _FakeVideoCapture(lambda: (True, _FakeFrame(b"device-check"))))
        capture = RtspStillCapture(_camera_config())
        with patch.object(RtspStillCapture, "_import_cv2", return_value=fake_cv2):
            with self.assertRaisesRegex(CaptureError, "rtsp_capture_stopped"):
                capture.capture_frame(timeout_seconds=1.0)
            self.assertEqual(fake_cv2.open_count, 0)
            uri = capture.capture_data_uri(timeout_seconds=1.0)

        self.assertEqual(base64.b64decode(uri.split(",", 1)[1]), b"device-check")
        self.assertTrue(fake_cv2.captures[0].released)

    def test_resident_stream_rejects_stale_frame_and_times_out_without_fallback(self) -> None:
        delivered_first = threading.Event()
        release_block = threading.Event()

        def read_fn():
            if not delivered_first.is_set():
                delivered_first.set()
                return True, _FakeFrame(b"stale-frame")
            release_block.wait(timeout=2.0)
            return False, None

        fake_cv2 = _FakeCv2(lambda _n: _FakeVideoCapture(read_fn))
        capture = RtspStillCapture(_camera_config(), max_frame_age_seconds=0.05)
        with patch.object(RtspStillCapture, "_import_cv2", return_value=fake_cv2):
            capture.start()
            try:
                self.assertTrue(delivered_first.wait(timeout=1.0))
                time.sleep(0.08)
                with self.assertRaisesRegex(CaptureError, "rtsp_capture_timeout"):
                    capture.capture_frame(timeout_seconds=0.1)
            finally:
                release_block.set()
                capture.close()

    def test_invalidate_after_ptz_discards_frame_from_in_flight_read(self) -> None:
        delivered_cached_frame = threading.Event()
        stale_read_started = threading.Event()
        finish_stale_read = threading.Event()
        stop_reads = threading.Event()

        def read_old_connection():
            if not delivered_cached_frame.is_set():
                delivered_cached_frame.set()
                return True, _FakeFrame(b"cached-before-ptz")
            if not stale_read_started.is_set():
                frame = _FakeFrame(b"read-before-ptz")
                stale_read_started.set()
                if finish_stale_read.wait(timeout=2.0):
                    return True, frame
            stop_reads.wait(timeout=2.0)
            return False, None

        def read_new_connection():
            if not stop_reads.wait(timeout=0.01):
                return True, _FakeFrame(b"after-ptz")
            return False, None

        fake_cv2 = _FakeCv2(
            lambda n: _FakeVideoCapture(read_old_connection if n == 1 else read_new_connection)
        )
        capture = RtspStillCapture(_camera_config())
        with patch.object(RtspStillCapture, "_import_cv2", return_value=fake_cv2):
            capture.start()
            try:
                self.assertTrue(stale_read_started.wait(timeout=1.0))
                uri_before, _ = capture.capture_frame(timeout_seconds=1.0)
                self.assertEqual(
                    base64.b64decode(uri_before.split(",", 1)[1]),
                    b"cached-before-ptz",
                )
                capture.invalidate_after_ptz()
                finish_stale_read.set()
                uri_after, _ = capture.capture_frame(timeout_seconds=1.0)
                self.assertEqual(
                    base64.b64decode(uri_after.split(",", 1)[1]),
                    b"after-ptz",
                )
                self.assertEqual(fake_cv2.open_count, 2)
                self.assertTrue(fake_cv2.captures[0].released)
            finally:
                finish_stale_read.set()
                stop_reads.set()
                capture.close()

    def test_invalidate_after_ptz_discards_connection_opened_during_ptz(self) -> None:
        old_open_started = threading.Event()
        finish_old_open = threading.Event()
        stop_reads = threading.Event()
        old_read = Mock(return_value=(True, _FakeFrame(b"opened-before-ptz")))

        def factory(open_index: int) -> _FakeVideoCapture:
            if open_index == 1:
                old_open_started.set()
                finish_old_open.wait(timeout=2.0)
                return _FakeVideoCapture(old_read)

            def read_new_connection():
                if not stop_reads.wait(timeout=0.01):
                    return True, _FakeFrame(b"opened-after-ptz")
                return False, None

            return _FakeVideoCapture(read_new_connection)

        fake_cv2 = _FakeCv2(factory)
        capture = RtspStillCapture(_camera_config())
        with patch.object(RtspStillCapture, "_import_cv2", return_value=fake_cv2):
            capture.start()
            try:
                self.assertTrue(old_open_started.wait(timeout=1.0))
                capture.invalidate_after_ptz()
                finish_old_open.set()
                uri, _ = capture.capture_frame(timeout_seconds=1.0)
                self.assertEqual(base64.b64decode(uri.split(",", 1)[1]), b"opened-after-ptz")
                self.assertTrue(fake_cv2.captures[0].released)
                old_read.assert_not_called()
            finally:
                finish_old_open.set()
                stop_reads.set()
                capture.close()

    def test_capture_after_ptz_reports_timeout_without_images(self) -> None:
        old_read_started = threading.Event()
        finish_old_read = threading.Event()
        new_read_started = threading.Event()
        stop_reads = threading.Event()

        def read_old_connection():
            if not old_read_started.is_set():
                old_read_started.set()
                if finish_old_read.wait(timeout=2.0):
                    return True, _FakeFrame(b"before-ptz")
            stop_reads.wait(timeout=2.0)
            return False, None

        def read_new_connection():
            new_read_started.set()
            stop_reads.wait(timeout=2.0)
            return False, None

        fake_cv2 = _FakeCv2(
            lambda n: _FakeVideoCapture(read_old_connection if n == 1 else read_new_connection)
        )
        app = TapoC220Connector(_app_config())
        app.http = Mock()
        app.ptz = Mock()
        with patch.object(RtspStillCapture, "_import_cv2", return_value=fake_cv2):
            app.capture.start()
            try:
                self.assertTrue(old_read_started.wait(timeout=1.0))
                app._handle_ptz_request(
                    {"request_id": "cap_req:ptz", "operation": "move_left", "amount": "small"}
                )
                finish_old_read.set()
                self.assertTrue(new_read_started.wait(timeout=1.0))
                app._handle_capture_request({"request_id": "cap_req:capture", "timeout_ms": 500})
                _path, payload = app.http.post.call_args.args
                self.assertEqual(payload["request_id"], "cap_req:capture")
                self.assertEqual(payload["result"]["error"], "rtsp_capture_timeout")
                self.assertEqual(payload["result"]["images"], [])
                self.assertIsNone(payload["result"]["captured_at"])
                self.assertEqual(fake_cv2.open_count, 2)
            finally:
                finish_old_read.set()
                stop_reads.set()
                app.capture.close()

    def test_resident_stream_reconnects_after_read_failure(self) -> None:
        stop_reads = threading.Event()

        def factory(open_index: int) -> _FakeVideoCapture:
            if open_index == 1:
                return _FakeVideoCapture(lambda: (False, None))

            def ok_read():
                if stop_reads.is_set():
                    return False, None
                time.sleep(0.01)
                return True, _FakeFrame(b"reconnected-frame")

            return _FakeVideoCapture(ok_read)

        fake_cv2 = _FakeCv2(factory)
        capture = RtspStillCapture(_camera_config(), max_frame_age_seconds=1.5)
        with (
            patch.object(tapo_capture, "RECONNECT_BACKOFF_SECONDS", 0.02),
            patch.object(RtspStillCapture, "_import_cv2", return_value=fake_cv2),
        ):
            capture.start()
            try:
                uri, _ = capture.capture_frame(timeout_seconds=1.0)
            finally:
                stop_reads.set()
                capture.close()

        self.assertGreaterEqual(fake_cv2.open_count, 2)
        self.assertEqual(base64.b64decode(uri.split(",", 1)[1]), b"reconnected-frame")

    def test_close_unblocks_waiting_capture_immediately(self) -> None:
        release_block = threading.Event()
        fake_cv2 = _FakeCv2(
            lambda _n: _FakeVideoCapture(lambda: (release_block.wait(timeout=2.0) and False, None))
        )
        capture = RtspStillCapture(_camera_config(), max_frame_age_seconds=1.5)
        errors: list[Exception] = []

        def worker() -> None:
            try:
                capture.capture_frame(timeout_seconds=5.0)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        with patch.object(RtspStillCapture, "_import_cv2", return_value=fake_cv2):
            capture.start()
            waiter = threading.Thread(target=worker)
            waiter.start()
            time.sleep(0.05)
            started = time.monotonic()
            release_block.set()
            capture.close()
            waiter.join(timeout=1.0)
            elapsed = time.monotonic() - started

        self.assertFalse(waiter.is_alive())
        self.assertLess(elapsed, 1.0)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], CaptureError)
        self.assertIn("rtsp_capture_stopped", str(errors[0]))

    def test_app_reports_frame_captured_at_and_invalidates_after_ptz(self) -> None:
        app = TapoC220Connector(_app_config())
        app.http = Mock()
        app.capture = Mock()
        app.capture.capture_frame.return_value = (
            "data:image/jpeg;base64,YWJj",
            "2026-11-23T19:00:00+09:00",
        )
        app.ptz = Mock()

        app._handle_capture_request({"request_id": "cap_req:1", "timeout_ms": 5000})
        app.http.post.assert_called_once()
        _path, payload = app.http.post.call_args.args
        self.assertIsNone(payload["result"]["error"])
        self.assertEqual(payload["result"]["captured_at"], "2026-11-23T19:00:00+09:00")
        self.assertEqual(payload["result"]["images"], ["data:image/jpeg;base64,YWJj"])

        app.http.post.reset_mock()
        app._handle_ptz_request(
            {"request_id": "cap_req:2", "operation": "move_left", "amount": "small"}
        )
        app.ptz.move.assert_called_once_with(operation="move_left", amount="small")
        app.capture.invalidate_after_ptz.assert_called_once_with()
        app.http.post.assert_called_once()


def test_resident_reader_discards_only_h264_sei_truncated_stderr(capfd) -> None:
    stop_reads = threading.Event()
    frame_ready = threading.Event()
    sei_line = b"[h264 @ 0xABC] SEI type 764 size 66 truncated at 65\n"
    decoder_error = b"[h264 @ 0xABC] error while decoding MB 0 0\n"

    def read_frame():
        if not frame_ready.is_set():
            os.write(2, sei_line + decoder_error)
            frame_ready.set()
            return True, _FakeFrame(b"frame")
        stop_reads.wait(timeout=2.0)
        return False, None

    def open_capture(_index: int) -> _FakeVideoCapture:
        os.write(2, sei_line)
        return _FakeVideoCapture(read_frame)

    capture = RtspStillCapture(_camera_config())
    with patch.object(RtspStillCapture, "_import_cv2", return_value=_FakeCv2(open_capture)):
        capture.start()
        try:
            capture.capture_frame(timeout_seconds=1.0)
        finally:
            stop_reads.set()
            capture.close()

    os.write(2, b"connector stderr after capture\n")
    assert capfd.readouterr().err == decoder_error.decode() + "connector stderr after capture\n"


if __name__ == "__main__":
    unittest.main()
