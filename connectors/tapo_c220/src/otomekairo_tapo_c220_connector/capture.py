from __future__ import annotations

import base64
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator
from urllib.parse import quote

from .config import CameraConfig


DEFAULT_MAX_FRAME_AGE_SECONDS = 1.5
RECONNECT_BACKOFF_SECONDS = 0.5


class CaptureError(RuntimeError):
    pass


# FFmpeg/libavcodec が RTSP デコード時に stderr へ出す既知ノイズ。
# 例: [h264 @ 0x29cbd800] SEI type 764 size 66 truncated at 65
_H264_SEI_TRUNCATED_RE = re.compile(
    rb"^\[h264 @ 0x[0-9a-fA-F]+\] SEI type \d+ size \d+ truncated at \d+$"
)
_stderr_filter_lock = threading.Lock()


def _is_h264_sei_truncated_line(line: bytes) -> bool:
    return _H264_SEI_TRUNCATED_RE.fullmatch(line.strip()) is not None


@contextmanager
def _suppress_h264_sei_truncated_stderr() -> Iterator[None]:
    """fd 2 上の h264 SEI truncated 行だけを落とし、他の stderr はそのまま通す。"""
    with _stderr_filter_lock:
        read_fd, write_fd = os.pipe()
        saved_stderr_fd = os.dup(2)
        os.dup2(write_fd, 2)
        os.close(write_fd)
        done = threading.Event()

        def _pump() -> None:
            buffer = b""
            try:
                while True:
                    try:
                        chunk = os.read(read_fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    buffer += chunk
                    while True:
                        newline_at = buffer.find(b"\n")
                        if newline_at < 0:
                            break
                        line = buffer[: newline_at + 1]
                        buffer = buffer[newline_at + 1 :]
                        if not _is_h264_sei_truncated_line(line):
                            os.write(saved_stderr_fd, line)
                if buffer and not _is_h264_sei_truncated_line(buffer):
                    os.write(saved_stderr_fd, buffer)
            finally:
                try:
                    os.close(read_fd)
                except OSError:
                    pass
                done.set()

        thread = threading.Thread(target=_pump, name="h264-sei-stderr-filter", daemon=True)
        thread.start()
        try:
            yield
        finally:
            # パイプ書き込み端（現在の fd 2）を閉じて pump を EOF させる。
            # saved_stderr_fd は pump が書き終わるまで閉じない。
            os.dup2(saved_stderr_fd, 2)
            done.wait(timeout=2.0)
            thread.join(timeout=0.1)
            os.close(saved_stderr_fd)


class RtspStillCapture:
    def __init__(
        self,
        config: CameraConfig,
        *,
        max_frame_age_seconds: float = DEFAULT_MAX_FRAME_AGE_SECONDS,
    ) -> None:
        self.config = config
        self.max_frame_age_seconds = max_frame_age_seconds
        self._condition = threading.Condition()
        self._stopped = True
        self._reader_thread: threading.Thread | None = None
        self._stream_generation = 0
        self._latest_frame: tuple[Any, float, str] | None = None
        self._last_error: str | None = None

    def start(self) -> None:
        with self._condition:
            if self._reader_thread is not None and self._reader_thread.is_alive():
                return
            self._stopped = False
            self._last_error = None
            thread = threading.Thread(
                target=self._reader_loop,
                name="tapo-rtsp-reader",
                daemon=True,
            )
            self._reader_thread = thread
            thread.start()

    def close(self) -> None:
        with self._condition:
            self._stopped = True
            thread = self._reader_thread
            self._latest_frame = None
            self._condition.notify_all()
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)

    def invalidate_after_ptz(self) -> None:
        with self._condition:
            self._stream_generation += 1
            self._latest_frame = None
            self._last_error = None
            self._condition.notify_all()

    def capture_data_uri(self, *, timeout_seconds: float | None = None) -> str:
        """診断用の単発取得を行う。"""
        data_uri, _captured_at = self._capture_oneshot(timeout_seconds=timeout_seconds)
        return data_uri

    def capture_frame(
        self,
        *,
        timeout_seconds: float | None = None,
        max_frame_age_seconds: float | None = None,
    ) -> tuple[str, str]:
        cv2 = self._import_cv2()
        timeout = timeout_seconds or self.config.rtsp_open_timeout_seconds
        max_frame_age = self.max_frame_age_seconds if max_frame_age_seconds is None else max_frame_age_seconds
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                if self._stopped:
                    raise CaptureError("rtsp_capture_stopped")
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    detail = f"rtsp_capture_timeout ({self._last_error})" if self._last_error else "rtsp_capture_timeout"
                    raise CaptureError(detail)
                if self._latest_frame is not None:
                    frame, frame_monotonic, captured_at = self._latest_frame
                    if now - frame_monotonic <= max_frame_age:
                        frame = frame.copy()
                        break
                self._condition.wait(timeout=remaining)
        return self._encode_jpeg_data_uri(cv2, frame), captured_at

    def _reader_loop(self) -> None:
        try:
            cv2 = self._import_cv2()
        except CaptureError as exc:
            with self._condition:
                self._last_error = str(exc)
                self._condition.notify_all()
            return

        with _suppress_h264_sei_truncated_stderr():
            self._read_rtsp(cv2)

    def _read_rtsp(self, cv2: Any) -> None:
        rtsp_url = self._rtsp_url()
        while True:
            with self._condition:
                if self._stopped:
                    return
                # 接続を開く途中で PTZ が完了した場合も、この接続を破棄する。
                generation = self._stream_generation
            capture = None
            try:
                capture = self._open_capture(cv2, rtsp_url)
                if not capture.isOpened():
                    raise CaptureError("rtsp_open_failed")
                while True:
                    with self._condition:
                        if self._stopped or generation != self._stream_generation:
                            break
                    ok, frame = capture.read()
                    if not ok or frame is None:
                        raise CaptureError("rtsp_read_failed")
                    now_mono = time.monotonic()
                    now_iso = datetime.now().astimezone().isoformat()
                    with self._condition:
                        if self._stopped or generation != self._stream_generation:
                            break
                        self._latest_frame = (frame, now_mono, now_iso)
                        self._last_error = None
                        self._condition.notify_all()
            except Exception as exc:  # noqa: BLE001
                with self._condition:
                    if not self._stopped and generation == self._stream_generation:
                        self._latest_frame = None
                        self._last_error = str(exc) or exc.__class__.__name__
                        self._condition.notify_all()
            finally:
                if capture is not None:
                    try:
                        capture.release()
                    except Exception:  # noqa: BLE001
                        pass
            with self._condition:
                self._condition.wait_for(
                    lambda: self._stopped or generation != self._stream_generation,
                    timeout=RECONNECT_BACKOFF_SECONDS,
                )

    def _capture_oneshot(self, *, timeout_seconds: float | None = None) -> tuple[str, str]:
        cv2 = self._import_cv2()
        timeout = timeout_seconds or self.config.rtsp_open_timeout_seconds
        deadline = time.monotonic() + timeout
        old_options = os.environ.get("OPENCV_FFMPEG_CAPTURE_OPTIONS")
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = f"rtsp_transport;{self.config.rtsp_transport}"
        try:
            with _suppress_h264_sei_truncated_stderr():
                capture = cv2.VideoCapture(self._rtsp_url(), cv2.CAP_FFMPEG)
                try:
                    while time.monotonic() < deadline:
                        ok, frame = capture.read()
                        if ok and frame is not None:
                            captured_at = datetime.now().astimezone().isoformat()
                            return self._encode_jpeg_data_uri(cv2, frame), captured_at
                        time.sleep(0.05)
                    raise CaptureError("rtsp_capture_timeout")
                finally:
                    capture.release()
        finally:
            if old_options is None:
                os.environ.pop("OPENCV_FFMPEG_CAPTURE_OPTIONS", None)
            else:
                os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = old_options

    def _open_capture(self, cv2: Any, rtsp_url: str) -> Any:
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = f"rtsp_transport;{self.config.rtsp_transport}"
        timeout_ms = max(1, int(self.config.rtsp_open_timeout_seconds * 1000))
        capture = cv2.VideoCapture(
            rtsp_url,
            cv2.CAP_FFMPEG,
            [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, timeout_ms, cv2.CAP_PROP_READ_TIMEOUT_MSEC, timeout_ms],
        )
        buffer_prop = getattr(cv2, "CAP_PROP_BUFFERSIZE", None)
        if buffer_prop is not None and hasattr(capture, "set"):
            capture.set(buffer_prop, 1)
        return capture

    def _encode_jpeg_data_uri(self, cv2: Any, frame: Any) -> str:
        encode_ok, encoded = cv2.imencode(
            ".jpg",
            frame,
            [int(cv2.IMWRITE_JPEG_QUALITY), self.config.jpeg_quality],
        )
        if not encode_ok:
            raise CaptureError("jpeg_encode_failed")
        image_bytes = encoded.tobytes()
        return "data:image/jpeg;base64," + base64.b64encode(image_bytes).decode("ascii")

    @staticmethod
    def _import_cv2() -> Any:
        try:
            import cv2  # type: ignore[import-not-found]
        except ImportError as exc:
            raise CaptureError("opencv-python is not installed.") from exc
        return cv2

    def _rtsp_url(self) -> str:
        username = quote(self.config.camera_username, safe="")
        password = quote(self.config.camera_password, safe="")
        host = self.config.host
        path = quote(self.config.rtsp_path, safe="/")
        return f"rtsp://{username}:{password}@{host}:{self.config.rtsp_port}/{path}"
