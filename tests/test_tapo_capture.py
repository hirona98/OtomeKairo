from __future__ import annotations

import base64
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
    IMWRITE_JPEG_QUALITY = 1

    def __init__(self, factory) -> None:
        self._factory = factory
        self.open_count = 0
        self.captures: list[_FakeVideoCapture] = []

    def VideoCapture(self, _url: str, _backend: int) -> _FakeVideoCapture:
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

    def test_invalidate_after_ptz_rejects_pre_ptz_frame_until_new_frame_arrives(self) -> None:
        allow_post_ptz = threading.Event()
        delivered_pre_ptz = threading.Event()
        stop_reads = threading.Event()

        def read_fn():
            if not delivered_pre_ptz.is_set():
                delivered_pre_ptz.set()
                return True, _FakeFrame(b"before-ptz")
            if not allow_post_ptz.wait(timeout=2.0):
                return False, None
            if stop_reads.is_set():
                return False, None
            time.sleep(0.01)
            return True, _FakeFrame(b"after-ptz")

        fake_cv2 = _FakeCv2(lambda _n: _FakeVideoCapture(read_fn))
        capture = RtspStillCapture(_camera_config(), max_frame_age_seconds=1.5)
        with patch.object(RtspStillCapture, "_import_cv2", return_value=fake_cv2):
            capture.start()
            try:
                uri_before, _ = capture.capture_frame(timeout_seconds=1.0)
                self.assertEqual(
                    base64.b64decode(uri_before.split(",", 1)[1]),
                    b"before-ptz",
                )
                capture.invalidate_after_ptz()

                def release_later() -> None:
                    time.sleep(0.05)
                    allow_post_ptz.set()

                releaser = threading.Thread(target=release_later)
                releaser.start()
                uri_after, _ = capture.capture_frame(timeout_seconds=1.0)
                releaser.join(timeout=1.0)
                self.assertEqual(
                    base64.b64decode(uri_after.split(",", 1)[1]),
                    b"after-ptz",
                )
            finally:
                allow_post_ptz.set()
                stop_reads.set()
                capture.close()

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


if __name__ == "__main__":
    unittest.main()
