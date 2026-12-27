from __future__ import annotations

import queue
import threading
import time
import weakref
from pathlib import Path
from typing import Any

from otomekairo.event_stream import EventStreamRegistry
from otomekairo.audio.runtime import AudioRuntime
from otomekairo.agent_skills import AgentSkillRegistry
from otomekairo.evidence import EvidenceResolver
from otomekairo.llm.client import LLMClient
from otomekairo.log_stream import LogStreamRegistry
from otomekairo.memory.consolidator import MemoryConsolidator
from otomekairo.recall.builder import RecallBuilder
from otomekairo.service.autonomous_run import ServiceAutonomousRunMixin
from otomekairo.service.agent_skills import ServiceAgentSkillsMixin
from otomekairo.service.audio import ServiceAudioMixin
from otomekairo.service.capability import ServiceCapabilityMixin
from otomekairo.service.common import ServiceError, configure_debug_log_stream_sink, debug_log
from otomekairo.service.cycle_coordinator import CycleCoordinator
from otomekairo.service.config.mixin import ServiceConfigMixin
from otomekairo.service.docs import ServiceDocsMixin
from otomekairo.service.environment import ServiceEnvironmentMixin
from otomekairo.observations import EnvironmentRuntime, validate_environment_config
from otomekairo.service.memory import ServiceMemoryMixin
from otomekairo.service.input.mixin import ServiceInputMixin
from otomekairo.service.persons import ServicePersonsMixin
from otomekairo.service.speech_output import ServiceSpeechOutputMixin
from otomekairo.service.spontaneous.mixin import ServiceSpontaneousMixin
from otomekairo.service.visual_daily import ServiceVisualDailyMixin
from otomekairo.store.file_store import FileStore
from otomekairo.tts import TtsRuntime


# サービス
class OtomeKairoService(
    ServiceEnvironmentMixin,
    ServiceAgentSkillsMixin,
    ServicePersonsMixin,
    ServiceSpeechOutputMixin,
    ServiceAudioMixin,
    ServiceCapabilityMixin,
    ServiceDocsMixin,
    ServiceAutonomousRunMixin,
    ServiceSpontaneousMixin,
    ServiceConfigMixin,
    ServiceInputMixin,
    ServiceVisualDailyMixin,
    ServiceMemoryMixin,
):
    def __init__(self, root_dir: Path) -> None:
        # 依存関係
        self._config_update_lock = threading.RLock()
        self._memory_set_work_counts: dict[str, int] = {}
        self._log_stream_registry = LogStreamRegistry()
        configure_debug_log_stream_sink(self._append_debug_log_stream_record)
        self.store = FileStore(root_dir)
        initial_state = self.store.read_state()
        self._environment_runtime = EnvironmentRuntime(validate_environment_config(
            initial_state["environment_settings"], camera_sources=initial_state["camera_sources"],
        ), resolve_ids=self.store.resolve_observation_ids)
        self._agent_skill_registry = AgentSkillRegistry.load(
            self.store.read_state().get("agent_skill_sources", {})
        )
        self.llm = LLMClient()
        self.recall = RecallBuilder(store=self.store, llm=self.llm)
        self.evidence = EvidenceResolver(store=self.store)
        self.memory = MemoryConsolidator(store=self.store, llm=self.llm)
        self._runtime_state_lock = threading.RLock()
        self._runtime_session_lock = threading.Lock()
        self._runtime_session_id: str | None = None
        self._runtime_session_last_touched_monotonic: float = 0.0
        self._cycle_coordinator = CycleCoordinator()
        self._wake_execution_lock = threading.Lock()
        self._pending_intent_candidates: list[dict[str, Any]] = []
        self._wake_runtime_state: dict[str, Any] = {
            "last_wake_at": None,
            "last_spontaneous_at": None,
            "interval_started_at": self._now_iso(),
            "retry_after": None,
            "speech_history_by_dedupe": {},
            "illuminance": {"policy_key": None, "light_state": "bright"},
            "active_user_response_cycle_count": 0,
        }
        self._wake_observation_runtime_state: dict[str, dict[str, Any]] = {}
        self._observation_history: dict[tuple, dict[str, Any]] = {}
        self._autonomous_run_execution_locks: weakref.WeakValueDictionary[str, threading.RLock] = (
            weakref.WeakValueDictionary()
        )
        self._background_thinking_stop_event: threading.Event | None = None
        self._background_thinking_thread: threading.Thread | None = None
        self._background_thinking_nudge = threading.Event()
        self._background_autonomous_run_stop_event: threading.Event | None = None
        self._background_autonomous_run_thread: threading.Thread | None = None
        self._background_memory_postprocess_stop_event: threading.Event | None = None
        self._background_memory_postprocess_thread: threading.Thread | None = None
        self._background_visual_daily_stop_event: threading.Event | None = None
        self._background_visual_daily_thread: threading.Thread | None = None
        self._memory_postprocess_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._memory_postprocess_runtime_state: dict[str, Any] = {
            "current_cycle_id": None,
        }
        self._visual_daily_runtime_state: dict[str, Any] = {
            "current_digest_id": None,
        }
        self._event_stream_registry = EventStreamRegistry()
        self._tts_runtime = TtsRuntime(self)
        self._capability_request_lock = threading.RLock()
        self._pending_capability_requests: dict[str, dict[str, Any]] = {}
        self._capability_runtime_state: dict[str, dict[str, Any]] = {}
        self._vision_source_runtime_state: dict[str, dict[str, Any]] = {}
        self._stream_event_lock = threading.Lock()
        self._next_stream_event_value = 1
        self._audio_runtime = AudioRuntime(self)
        self.recover_capability_runtime_state_after_startup()
        self.recover_autonomous_run_runtime_state_after_startup()
        debug_log("Service", "initialized")

    def _append_debug_log_stream_record(self, record: dict[str, Any]) -> None:
        self._log_stream_registry.append_logs([record])

    def close_log_streams(self) -> None:
        self._log_stream_registry.close_all()

    def begin_runtime_session(self) -> dict[str, Any]:
        with self._runtime_session_lock:
            if self._runtime_session_id is not None:
                raise RuntimeError("Runtime session already started.")
            session = self.store.start_runtime_session(started_at=self._now_iso())
            self._runtime_session_id = session["session_id"]
            self._runtime_session_last_touched_monotonic = time.monotonic()
        debug_log("Service", f"runtime_session started session_id={session['session_id']}")
        return session

    def touch_runtime_session(self, *, min_interval_seconds: float = 0.0) -> None:
        now_monotonic = time.monotonic()
        with self._runtime_session_lock:
            session_id = self._runtime_session_id
            if session_id is None:
                return
            if (
                min_interval_seconds > 0.0
                and (now_monotonic - self._runtime_session_last_touched_monotonic) < min_interval_seconds
            ):
                return
            self.store.touch_runtime_session(session_id=session_id, seen_at=self._now_iso())
            self._runtime_session_last_touched_monotonic = now_monotonic

    def end_runtime_session(self, *, reason: str | None = None) -> dict[str, Any] | None:
        with self._runtime_session_lock:
            session_id = self._runtime_session_id
            if session_id is None:
                return None
            session = self.store.end_runtime_session(
                session_id=session_id,
                ended_at=self._now_iso(),
                end_reason=reason,
            )
            self._runtime_session_id = None
            self._runtime_session_last_touched_monotonic = 0.0
        debug_log(
            "Service",
            f"runtime_session ended session_id={session['session_id']} reason={session['end_reason'] or '-'}",
        )
        return session

    def _persist_cycle_records(self, **records: Any) -> None:
        # 終了・定期更新と直列化し、保存成功時だけスロットルを進める。
        with self._runtime_session_lock:
            session_id = self._runtime_session_id
            touch = (session_id, self._now_iso()) if session_id is not None else None
            self.store.persist_cycle_records(**records, runtime_touch=touch)
            if touch is not None:
                self._runtime_session_last_touched_monotonic = time.monotonic()

    def start_background_thinking_scheduler(self) -> None:
        # 既存
        with self._runtime_state_lock:
            if self._background_thinking_thread is not None and self._background_thinking_thread.is_alive():
                debug_log("Wake", "background thinking scheduler already running")
                return

            stop_event = threading.Event()
            thread = threading.Thread(
                target=self._background_thinking_loop,
                args=(stop_event,),
                name="otomekairo-background-thinking",
                daemon=True,
            )
            self._background_thinking_stop_event = stop_event
            self._background_thinking_thread = thread
            self._background_thinking_nudge.clear()

        # 開始
        thread.start()

    def stop_background_thinking_scheduler(self) -> None:
        # スナップショット
        with self._runtime_state_lock:
            stop_event = self._background_thinking_stop_event
            thread = self._background_thinking_thread
            self._background_thinking_stop_event = None
            self._background_thinking_thread = None

        # 停止
        if stop_event is not None:
            stop_event.set()
        self._background_thinking_nudge.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        debug_log("Wake", "background thinking scheduler stopped")
