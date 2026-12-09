import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from otomekairo.audio.amivoice import AmiVoiceError
from otomekairo.audio.models import SpeakerIdentification
from otomekairo.audio.runtime import AUDIO_FORMAT, QueuedUtterance
from otomekairo.audio.segmenter import (
    AudioSegmenter,
    FRAME_BYTES,
    SegmentedUtterance,
)
from otomekairo.service.app import OtomeKairoService


class FakeVad:
    def __init__(self, probabilities: list[float]) -> None:
        self.probabilities = iter(probabilities)

    def reset(self) -> None:
        return

    def float32_samples(self, samples: list[int]) -> list[int]:
        return samples

    def infer(self, samples: list[int]) -> float:
        return next(self.probabilities)


class FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed = False
        self._condition = threading.Condition()

    def send_json(self, payload: dict) -> None:
        with self._condition:
            self.sent.append(payload)
            self._condition.notify_all()

    def wait_for_message(self, message_type: str) -> bool:
        with self._condition:
            return self._condition.wait_for(
                lambda: any(payload["type"] == message_type for payload in self.sent),
                timeout=2,
            )

    def close(self) -> None:
        self.closed = True


class AudioSegmenterTests(unittest.TestCase):
    def test_vad_probability_is_held_between_windows_and_cleared_on_reset(self) -> None:
        segmenter = AudioSegmenter(FakeVad([0.85, 0.2]), probability_threshold=0.5)
        frame = bytes(FRAME_BYTES)

        # 20ms frameと32ms推論windowの境界が異なっても直近推論値を保つ。
        self.assertIsNone(segmenter.feed_frame(frame).vad_probability)
        self.assertEqual(segmenter.feed_frame(frame).vad_probability, 0.85)
        self.assertEqual(segmenter.feed_frame(frame).vad_probability, 0.85)
        self.assertEqual(segmenter.feed_frame(frame).vad_probability, 0.2)
        segmenter.reset()
        self.assertIsNone(segmenter.feed_frame(frame).vad_probability)

    def test_builds_exact_prebuffer_and_trailing_views(self) -> None:
        # 512 sampleの陽性16回で最短発話を成立させ、末尾500msを切り出す。
        vad = FakeVad([0.9] * 16 + [0.1] * 16)
        segmenter = AudioSegmenter(vad, probability_threshold=0.5)
        utterances = []

        for _ in range(52):
            update = segmenter.feed_frame(bytes(FRAME_BYTES))
            utterances.extend(update.utterances)

        self.assertEqual(len(utterances), 1)
        utterance = utterances[0]
        self.assertEqual(utterance.voiced_samples, 8192)
        self.assertEqual(len(utterance.speaker_pcm16le), (8192 + 1600) * 2)
        self.assertEqual(len(utterance.amivoice_pcm16le), (8192 + 8000) * 2)

    def _feed_windows(self, probabilities, values):
        segmenter = AudioSegmenter(FakeVad(probabilities), probability_threshold=0.5)
        pcm = b"".join(value.to_bytes(2, "little", signed=True) * 512 for value in values)
        pcm += bytes(-len(pcm) % FRAME_BYTES)
        utterances = []
        for offset in range(0, len(pcm), FRAME_BYTES):
            utterances.extend(segmenter.feed_frame(pcm[offset : offset + FRAME_BYTES]).utterances)
        return segmenter, utterances

    def test_speaker_padding_retains_edges_without_counting_as_voiced_time(self) -> None:
        _, utterances = self._feed_windows(
            [0.1] * 20 + [0.9] * 64 + [0.1] * 20,
            [-1] * 20 + [2] * 64 + [3] * 20,
        )
        utterance, = utterances
        self.assertEqual(utterance.voiced_samples, 64 * 512)
        self.assertEqual(
            utterance.speaker_pcm16le,
            b"\xff\xff" * 1600 + b"\x02\x00" * (64 * 512) + b"\x03\x00" * 1600,
        )
        self.assertEqual(
            utterance.amivoice_pcm16le,
            b"\xff\xff" * 8000 + b"\x02\x00" * (64 * 512) + b"\x03\x00" * 8000,
        )

    def test_hysteresis_keeps_weak_speech_after_a_positive_start(self) -> None:
        _, utterances = self._feed_windows(
            [0.4] * 4 + [0.9] + [0.4] * 20 + [0.1] * 16,
            [1] * 41,
        )
        utterance, = utterances
        self.assertEqual(utterance.voiced_samples, 21 * 512)

    def test_padding_does_not_allow_a_short_utterance(self) -> None:
        _, utterances = self._feed_windows(
            [0.1] * 20 + [0.9] * 10 + [0.1] * 16,
            [1] * 46,
        )
        self.assertEqual(utterances, [])

    def test_forced_split_measures_duration_without_prebuffer(self) -> None:
        _, utterances = self._feed_windows(
            [0.1] * 20 + [0.9] * 469 + [0.1] * 16,
            [1] * 505,
        )
        utterance, = utterances
        self.assertTrue(utterance.forced_split)
        self.assertEqual(utterance.voiced_samples, 469 * 512)
        self.assertEqual(len(utterance.speaker_pcm16le), (1600 + 469 * 512) * 2)


class AudioRuntimeControlTests(unittest.TestCase):
    def test_unregistered_speaker_keeps_metering_and_allows_remote_enrollment(self) -> None:
        # 話者未登録中はPCMを監視し、接続中UIから現在の入力元で登録を開始する。
        with TemporaryDirectory() as temp_dir:
            service = OtomeKairoService(Path(temp_dir))
            try:
                state = service.store.read_state()
                state["console_access_token"] = "token"
                state["microphone_settings"]["input_source"] = "local_microphone"
                state["microphone_settings"]["local_input_device"] = {
                    "host_api": "ALSA",
                    "name": "USB Audio Device",
                }
                selected_avatar = state["avatars"][state["selected_avatar_id"]]
                selected_avatar["stt"]["enabled"] = True
                selected_avatar["stt"]["api_key"] = "test-api-key"
                service.store.write_state(state)
                service._audio_runtime.reload_settings()

                person = service.create_person(
                    "token",
                    {"display_name": "テスト"},
                )
                event_socket = FakeWebSocket()
                event_session_id = service.register_event_stream_connection(
                    event_socket
                )
                service.handle_event_stream_message(
                    event_session_id,
                    {
                        "type": "hello",
                        "client_id": "web-audio-test",
                        "client_kind": "browser",
                        "caps": [],
                        "event_subscriptions": ["audio_runtime_state"],
                    },
                )

                audio_socket = FakeWebSocket()
                audio_session_id = service.register_audio_stream_connection(
                    audio_socket,
                    endpoint_source="local_microphone",
                )
                service.handle_audio_stream_message(
                    audio_session_id,
                    "text",
                    json.dumps(
                        {
                            "type": "audio_start",
                            "protocol_version": "2",
                            "client_id": "microphone-connector-main",
                            "input_source": "local_microphone",
                            "input_session_id": None,
                            "format": AUDIO_FORMAT,
                            "device": {
                                "host_api": "ALSA",
                                "name": "USB Audio Device",
                            },
                            "capture_settings": {
                                "source_sample_rate": 48000,
                            },
                        }
                    ).encode("utf-8"),
                )

                runtime_state = service._audio_runtime.snapshot()
                self.assertEqual(set(runtime_state["model_ids"]), {"silero_vad", "speaker_embedding"})
                self.assertEqual(
                    runtime_state["model_ids"]["speaker_embedding"],
                    service._audio_runtime._models.speaker_model_id,
                )
                self.assertIsNone(audio_socket.sent[0]["paused_reason"])
                self.assertEqual(
                    runtime_state["conversation_input_blocked_reason"],
                    "speaker_enrollment_required",
                )

                for _ in range(2):
                    service.handle_audio_stream_message(
                        audio_session_id,
                        "binary",
                        b"\x01\x00" * (FRAME_BYTES // 2),
                    )
                runtime_state = service._audio_runtime.snapshot()
                self.assertIsNotNone(runtime_state["vad"]["probability"])
                self.assertIsNotNone(runtime_state["vad"]["dbfs"])

                enrollment = service.start_audio_speaker_enrollment(
                    "token",
                    {
                        "owner_client_id": "web-audio-test",
                        "person_ref": person["person_ref"],
                    },
                )
                self.assertEqual(enrollment["owner_client_id"], "web-audio-test")
                self.assertIsNone(
                    service._audio_runtime.snapshot()[
                        "conversation_input_blocked_reason"
                    ]
                )
            finally:
                service.close_audio_runtime()

    def test_local_microphone_starts_without_display_delivery_target(self) -> None:
        # チャット配送先とは独立してローカル入力leaseを開始する。
        with TemporaryDirectory() as temp_dir:
            service = OtomeKairoService(Path(temp_dir))
            try:
                state = service.store.read_state()
                state["console_access_token"] = "token"
                state["microphone_settings"]["input_source"] = "local_microphone"
                state["microphone_settings"]["local_input_device"] = {
                    "host_api": "ALSA",
                    "name": "USB Audio Device",
                }
                state["microphone_settings"]["console"] = {
                    "client_id": "console-main",
                    "input_device": None,
                }
                service.store.write_state(state)
                service._audio_runtime.reload_settings()

                event_socket = FakeWebSocket()
                event_session_id = service.register_event_stream_connection(
                    event_socket
                )
                service.handle_event_stream_message(
                    event_session_id,
                    {
                        "type": "hello",
                        "client_id": "console-main",
                        "client_kind": "cocoro_console",
                        "caps": [],
                        "event_subscriptions": [
                            "conversation_input",
                            "assistant_message",
                            "audio_runtime_state",
                        ],
                    },
                )

                audio_socket = FakeWebSocket()
                audio_session_id = service.register_audio_stream_connection(
                    audio_socket,
                    endpoint_source="local_microphone",
                )
                service.handle_audio_stream_message(
                    audio_session_id,
                    "text",
                    json.dumps(
                        {
                            "type": "audio_start",
                            "protocol_version": "2",
                            "client_id": "microphone-connector-main",
                            "input_source": "local_microphone",
                            "input_session_id": None,
                            "format": AUDIO_FORMAT,
                            "device": {
                                "host_api": "ALSA",
                                "name": "USB Audio Device",
                            },
                            "capture_settings": {
                                "source_sample_rate": 48000,
                            },
                        }
                    ).encode("utf-8"),
                )

                self.assertEqual(audio_socket.sent[0]["type"], "audio_started")
                self.assertEqual(
                    audio_socket.sent[0]["paused_reason"],
                    "stt_disabled",
                )
                self.assertNotIn("response_client_id", service._audio_runtime.snapshot())
            finally:
                service.close_audio_runtime()

    def test_web_lease_can_enter_enrollment_when_stt_is_disabled(self) -> None:
        # 通常入力をpauseしたまま同じleaseを話者登録へ切り替える。
        with TemporaryDirectory() as temp_dir:
            service = OtomeKairoService(Path(temp_dir))
            try:
                state = service.store.read_state()
                state["console_access_token"] = "token"
                state["microphone_settings"]["input_source"] = "web_microphone"
                service.store.write_state(state)
                service._audio_runtime.reload_settings()

                person = service.create_person(
                    "token",
                    {"display_name": "テスト"},
                )

                event_socket = FakeWebSocket()
                event_session_id = service.register_event_stream_connection(
                    event_socket
                )
                service.handle_event_stream_message(
                    event_session_id,
                    {
                        "type": "hello",
                        "client_id": "web-audio-test",
                        "client_kind": "browser",
                        "caps": [],
                        "event_subscriptions": [
                            "conversation_input",
                            "assistant_message",
                            "audio_runtime_state",
                        ],
                    },
                )

                input_session = service.start_web_audio_input_session(
                    "token",
                    {
                        "owner_client_id": "web-audio-test",
                    },
                )
                self.assertEqual(input_session["input_source"], "web_microphone")

                audio_socket = FakeWebSocket()
                audio_session_id = service.register_audio_stream_connection(
                    audio_socket,
                    endpoint_source="web_microphone",
                )
                service.handle_audio_stream_message(
                    audio_session_id,
                    "text",
                    json.dumps(
                        {
                            "type": "audio_start",
                            "protocol_version": "2",
                            "client_id": "web-audio-test",
                            "input_source": "web_microphone",
                            "input_session_id": input_session[
                                "input_session_id"
                            ],
                            "format": AUDIO_FORMAT,
                            "device": None,
                            "capture_settings": {
                                "source_sample_rate": 48000,
                                "echo_cancellation": None,
                                "noise_suppression": None,
                                "auto_gain_control": False,
                                "device_id_present": True,
                            },
                        }
                    ).encode("utf-8"),
                )

                self.assertEqual(audio_socket.sent[0]["type"], "audio_started")
                self.assertEqual(
                    audio_socket.sent[0]["paused_reason"],
                    "stt_disabled",
                )

                enrollment = service.start_audio_speaker_enrollment(
                    "token",
                    {
                        "owner_client_id": "web-audio-test",
                        "person_ref": person["person_ref"],
                    },
                )

                self.assertEqual(enrollment["completed_samples"], 0)
                self.assertTrue(audio_socket.wait_for_message("audio_resumed"))
                self.assertEqual(
                    service._audio_runtime.snapshot()["mode"],
                    "enrollment",
                )
            finally:
                service.close_audio_runtime()

    def test_web_input_session_uses_each_saved_source(self) -> None:
        # Web入力sessionはrequest値ではなく保存済み入力元からsourceを確定する。
        with TemporaryDirectory() as temp_dir:
            service = OtomeKairoService(Path(temp_dir))
            try:
                state = service.store.read_state()
                state["console_access_token"] = "token"
                service.store.write_state(state)

                event_socket = FakeWebSocket()
                event_session_id = service.register_event_stream_connection(
                    event_socket
                )
                service.handle_event_stream_message(
                    event_session_id,
                    {
                        "type": "hello",
                        "client_id": "web-audio-test",
                        "client_kind": "browser",
                        "caps": [],
                        "event_subscriptions": [
                            "conversation_input",
                            "assistant_message",
                            "audio_runtime_state",
                        ],
                    },
                )

                for input_source in (
                    "local_microphone",
                    "console_microphone",
                    "web_microphone",
                ):
                    with self.subTest(input_source=input_source):
                        state = service.store.read_state()
                        state["microphone_settings"]["input_source"] = input_source
                        service.store.write_state(state)
                        service._audio_runtime.reload_settings()

                        session = service.start_web_audio_input_session(
                            "token",
                            {"owner_client_id": "web-audio-test"},
                        )

                        self.assertEqual(session["input_source"], input_source)
                        self.assertNotIn("response_client_id", service._audio_runtime.snapshot())
                        service.stop_web_audio_input_session(
                            "token",
                            session["input_session_id"],
                        )

                state = service.store.read_state()
                state["microphone_settings"]["input_source"] = "local_microphone"
                service.store.write_state(state)
                service._audio_runtime.reload_settings()
                service.start_web_audio_input_session(
                    "token",
                    {"owner_client_id": "web-audio-test"},
                )
                state = service.store.read_state()
                state["microphone_settings"]["vad_probability_threshold"] = 0.55
                service.store.write_state(state)

                service._audio_runtime.reload_settings()

                self.assertIsNone(service._audio_runtime._web_input_session)
            finally:
                service.close_audio_runtime()

    def test_console_microphone_web_session_has_no_response_client_state(self) -> None:
        # Web入力session中もチャット配送先をruntime stateへ持たない。
        with TemporaryDirectory() as temp_dir:
            service = OtomeKairoService(Path(temp_dir))
            try:
                state = service.store.read_state()
                state["console_access_token"] = "token"
                state["microphone_settings"]["input_source"] = "console_microphone"
                state["microphone_settings"]["console"] = {
                    "client_id": "console-main",
                    "input_device": {
                        "device_id": "console-device",
                        "name": "Console Microphone",
                    },
                }
                service.store.write_state(state)
                service._audio_runtime.reload_settings()

                event_socket = FakeWebSocket()
                event_session_id = service.register_event_stream_connection(
                    event_socket
                )
                service.handle_event_stream_message(
                    event_session_id,
                    {
                        "type": "hello",
                        "client_id": "web-audio-test",
                        "client_kind": "browser",
                        "caps": [],
                        "event_subscriptions": [
                            "conversation_input",
                            "assistant_message",
                            "audio_runtime_state",
                        ],
                    },
                )
                service.start_web_audio_input_session(
                    "token",
                    {"owner_client_id": "web-audio-test"},
                )

                audio_socket = FakeWebSocket()
                audio_session_id = service.register_audio_stream_connection(
                    audio_socket,
                    endpoint_source="console_microphone",
                )
                service.handle_audio_stream_message(
                    audio_session_id,
                    "text",
                    json.dumps(
                        {
                            "type": "audio_start",
                            "protocol_version": "2",
                            "client_id": "console-main",
                            "input_source": "console_microphone",
                            "input_session_id": None,
                            "format": AUDIO_FORMAT,
                            "device": {
                                "device_id": "console-device",
                                "name": "Console Microphone",
                            },
                            "capture_settings": {
                                "source_sample_rate": 48000,
                            },
                        }
                    ).encode("utf-8"),
                )

                self.assertEqual(audio_socket.sent[0]["type"], "audio_started")
                self.assertNotIn("response_client_id", service._audio_runtime.snapshot())
            finally:
                service.close_audio_runtime()

    def test_last_utterance_result_exposes_threshold_met(self) -> None:
        # 識別 similarity としきい値超過を result_code に依存せず返す。
        with TemporaryDirectory() as temp_dir:
            service = OtomeKairoService(Path(temp_dir))
            try:
                state = service.store.read_state()
                state["microphone_settings"][
                    "speaker_recognition_threshold"
                ] = 0.6
                service.store.write_state(state)
                service._audio_runtime.reload_settings()

                item = QueuedUtterance(
                    utterance_seq=1,
                    source="local_microphone",
                    source_client_id="microphone-connector-main",
                    lease_generation=1,
                    settings_generation=1,
                    work_generation=1,
                    explicit_input=False,
                    utterance=SegmentedUtterance(
                        amivoice_pcm16le=b"\x00\x00" * 8000,
                        speaker_pcm16le=b"\x00\x00" * 8000,
                        voiced_samples=8000,
                        forced_split=False,
                    ),
                )
                accepted = service._audio_runtime._build_last_result(
                    item=item,
                    result_code="accepted",
                    stt_ms=10.0,
                    speaker_ms=5.0,
                    stt_error=None,
                    identification=SpeakerIdentification(
                        person_ref="person:voice:test",
                        accepted=True,
                        top1_person_ref="person:voice:test",
                        top1_similarity=0.72,
                        top2_person_ref=None,
                        top2_similarity=None,
                    ),
                )
                self.assertEqual(accepted["top1_similarity"], 0.72)
                self.assertIsNone(accepted["top2_similarity"])
                self.assertTrue(accepted["threshold_met"])
                self.assertNotIn("speaker_candidates", accepted)

                unidentified = service._audio_runtime._build_last_result(
                    item=item,
                    result_code="speaker_unidentified",
                    stt_ms=10.0,
                    speaker_ms=5.0,
                    stt_error=None,
                    identification=SpeakerIdentification(
                        person_ref=None,
                        accepted=False,
                        top1_person_ref="person:voice:a",
                        top1_similarity=0.55,
                        top2_person_ref="person:voice:b",
                        top2_similarity=0.5,
                    ),
                )
                self.assertEqual(unidentified["top1_similarity"], 0.55)
                self.assertEqual(unidentified["top2_similarity"], 0.5)
                self.assertFalse(unidentified["threshold_met"])
                self.assertEqual(
                    unidentified["speaker_candidates"],
                    [
                        {
                            "person_ref": "person:voice:a",
                            "similarity": 0.55,
                        },
                        {
                            "person_ref": "person:voice:b",
                            "similarity": 0.5,
                        },
                    ],
                )
            finally:
                service.close_audio_runtime()

    def test_speaker_unidentified_is_not_written_to_debug_log(self) -> None:
        with TemporaryDirectory() as temp_dir:
            service = OtomeKairoService(Path(temp_dir))
            try:
                item = QueuedUtterance(
                    utterance_seq=2,
                    source="local_microphone",
                    source_client_id="microphone-connector-main",
                    lease_generation=1,
                    settings_generation=1,
                    work_generation=1,
                    explicit_input=False,
                    utterance=SegmentedUtterance(
                        amivoice_pcm16le=b"\x00\x00" * 8000,
                        speaker_pcm16le=b"\x00\x00" * 8000,
                        voiced_samples=8000,
                        forced_split=False,
                    ),
                )
                identification = SpeakerIdentification(
                    person_ref=None,
                    accepted=False,
                    top1_person_ref=None,
                    top1_similarity=-0.0042,
                    top2_person_ref=None,
                    top2_similarity=None,
                )

                with patch("otomekairo.audio.runtime.debug_log") as debug_log:
                    service._audio_runtime._log_utterance_result(
                        item=item,
                        result_code="speaker_unidentified",
                        stt_ms=1566.9,
                        speaker_ms=149.9,
                        stt_error=None,
                        identification=identification,
                    )

                debug_log.assert_not_called()
            finally:
                service.close_audio_runtime()

    def test_stt_configuration_error_is_not_written_to_debug_log(self) -> None:
        with TemporaryDirectory() as temp_dir:
            service = OtomeKairoService(Path(temp_dir))
            try:
                item = QueuedUtterance(
                    utterance_seq=3,
                    source="local_microphone",
                    source_client_id="microphone-connector-main",
                    lease_generation=1,
                    settings_generation=1,
                    work_generation=1,
                    explicit_input=False,
                    utterance=SegmentedUtterance(
                        amivoice_pcm16le=b"\x00\x00" * 8000,
                        speaker_pcm16le=b"\x00\x00" * 8000,
                        voiced_samples=8000,
                        forced_split=False,
                    ),
                )
                identification = SpeakerIdentification(
                    person_ref=None,
                    accepted=False,
                    top1_person_ref=None,
                    top1_similarity=0.0221,
                    top2_person_ref=None,
                    top2_similarity=None,
                )
                stt_error = AmiVoiceError(
                    "provider_error",
                    "AmiVoice rejected its configuration.",
                    provider_code="o",
                )

                with patch("otomekairo.audio.runtime.debug_log") as debug_log:
                    service._audio_runtime._log_utterance_result(
                        item=item,
                        result_code="stt_configuration_error",
                        stt_ms=195.9,
                        speaker_ms=244.9,
                        stt_error=stt_error,
                        identification=identification,
                    )

                debug_log.assert_not_called()
            finally:
                service.close_audio_runtime()

    def test_snapshot_resolves_audio_output_client_count_for_cocoro_console_priority(
        self,
    ) -> None:
        with TemporaryDirectory() as temp_dir:
            service = OtomeKairoService(Path(temp_dir))
            try:
                state = service.store.read_state()
                state["audio_output_settings"]["destination"] = "cocoro_console"
                service.store.write_state(state)

                local_socket = FakeWebSocket()
                local_session_id = service.register_event_stream_connection(local_socket)
                service.handle_event_stream_message(
                    local_session_id,
                    {
                        "type": "hello",
                        "client_id": "microphone-connector-main:audio-output",
                        "client_kind": "otomekairo_audio",
                        "caps": [],
                        "event_subscriptions": ["assistant_audio"],
                    },
                )

                with patch("otomekairo.defaults.os.name", "posix"):
                    snapshot = service._audio_runtime.snapshot()
                    self.assertEqual(
                        snapshot["audio_output_destination"],
                        "cocoro_console",
                    )
                    self.assertEqual(snapshot["audio_output_client_count"], 1)

                with patch("otomekairo.defaults.os.name", "nt"):
                    windows_snapshot = service._audio_runtime.snapshot()
                    self.assertEqual(
                        windows_snapshot["audio_output_destination"],
                        "cocoro_console",
                    )
                    self.assertEqual(windows_snapshot["audio_output_client_count"], 0)

                for client_id in ("console-1", "console-2"):
                    console_socket = FakeWebSocket()
                    console_session_id = service.register_event_stream_connection(
                        console_socket
                    )
                    service.handle_event_stream_message(
                        console_session_id,
                        {
                            "type": "hello",
                            "client_id": client_id,
                            "client_kind": "cocoro_console",
                            "caps": [],
                            "event_subscriptions": ["assistant_audio"],
                        },
                    )

                with patch("otomekairo.defaults.os.name", "posix"):
                    preferred_snapshot = service._audio_runtime.snapshot()
                    self.assertEqual(
                        preferred_snapshot["audio_output_destination"],
                        "cocoro_console",
                    )
                    self.assertEqual(preferred_snapshot["audio_output_client_count"], 2)
            finally:
                service.close_audio_runtime()


if __name__ == "__main__":
    unittest.main()
