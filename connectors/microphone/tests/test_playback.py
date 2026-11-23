from __future__ import annotations

import io
import json
import threading
import unittest
import wave
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from otomekairo_microphone_connector import app


DEVICE = {"host_api": "ALSA", "name": "Fixture speaker"}


def wav_sample() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        writer.writeframes(bytes(1600))
    return buffer.getvalue()


class PlaybackSocket:
    def __init__(self, payloads: list[bytes], first_started: threading.Event, after_second_wav) -> None:
        self.messages = iter(
            message for wav in payloads for message in (
                json.dumps({"type": "assistant_audio", "data": {"status": "succeeded", "byte_count": len(wav)}}),
                wav,
            )
        )
        self.first_started = first_started
        self.after_second_wav = after_second_wav
        self.reads = 0

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def send(self, _message: str) -> None:
        pass

    def recv(self, *, timeout: float):
        if self.reads == 2 and not self.first_started.wait(timeout=3):
            raise RuntimeError("The first WAV did not start.")
        self.reads += 1
        try:
            item = next(self.messages)
        except StopIteration:
            raise AssertionError("No more WAVs expected.") from None
        if self.reads == 4:
            self.after_second_wav()
        return item


class PlaybackTests(unittest.TestCase):
    def connector(self):
        connector = app.MicrophoneConnector.__new__(app.MicrophoneConnector)
        connector.config = SimpleNamespace(
            server=SimpleNamespace(base_url="https://localhost", request_timeout_seconds=1.0),
            client_id="fixture",
        )
        connector._access_token = "fixture"
        connector._ssl_context = None
        connector._list_alsa_devices = lambda **_: [{**DEVICE, "device_index": 2}]
        return connector

    def test_switch_aborts_current_wav_and_waits_for_the_old_device(self):
        connector = self.connector()
        switched = threading.Event()
        first_started = threading.Event()
        closing = threading.Event()
        allow_close = threading.Event()
        playback_stop = None
        play_wav = connector._play_wav

        def capture_stop(payload, *, device_index, stop_event):
            nonlocal playback_stop
            playback_stop = stop_event
            play_wav(payload, device_index=device_index, stop_event=stop_event)

        connector._play_wav = capture_stop
        connector._fetch_output_state = lambda: {
            "destination": "cocoro_console" if switched.is_set() else "otomekairo",
            "local_output_device": DEVICE,
        }
        clock = SimpleNamespace(monotonic=lambda: 20.0 if switched.is_set() else 10.0)
        socket = PlaybackSocket([wav_sample(), wav_sample()], first_started, switched.set)

        def write(_data):
            first_started.set()
            self.assertTrue(playback_stop.wait(timeout=3))

        def close(*_args):
            closing.set()
            self.assertTrue(allow_close.wait(timeout=3))

        output = Mock(write=Mock(side_effect=write))
        stream = Mock()
        stream.__enter__ = Mock(return_value=output)
        stream.__exit__ = Mock(side_effect=close)
        with patch.object(app, "time", clock), patch.object(app, "connect", return_value=socket), patch.object(
            app.sounddevice, "RawOutputStream", return_value=stream,
        ) as open_stream, ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(connector._run_playback_connection, "otomekairo", DEVICE, 2)
            try:
                self.assertTrue(closing.wait(timeout=2))
                self.assertFalse(result.done())
            finally:
                allow_close.set()
            with self.assertRaises(app.ReconnectRequested):
                result.result(timeout=2)

        open_stream.assert_called_once()
        output.write.assert_called_once()
        output.abort.assert_called_once()

    def test_full_queue_fails_explicitly_and_discards_waiting_audio(self):
        connector = self.connector()
        connector._fetch_output_state = lambda: {"destination": "otomekairo", "local_output_device": DEVICE}
        first_started = threading.Event()
        finished = threading.Event()
        played = []

        def play(payload, *, device_index, stop_event):
            played.append((payload, device_index))
            first_started.set()
            self.assertTrue(stop_event.wait(timeout=3))
            finished.set()

        connector._play_wav = play
        wav = wav_sample()
        socket = PlaybackSocket([wav] * (app.MAX_WAITING_PLAYBACKS + 2), first_started, lambda: None)
        with patch.object(app, "connect", return_value=socket):
            with self.assertRaisesRegex(app.ConnectorError, "queue is full"):
                connector._run_playback_connection("otomekairo", DEVICE, 2)

        self.assertTrue(finished.is_set())
        self.assertEqual(played, [(wav, 2)])
