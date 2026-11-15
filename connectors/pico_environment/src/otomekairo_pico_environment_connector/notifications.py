from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from typing import Any, Callable

from .config import SensorWake


class SensorNotifier:
    """One active wake and one pending batch, retaining the latest trigger per channel."""

    def __init__(self, config: dict[str, SensorWake], send: Callable[[dict[str, Any], float], None]):
        self.config = config
        self.send = send
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pico-sensor-wake")
        self.future: Future | None = None
        self.pending: dict[str, Any] | None = None
        self.last_started: dict[str, float] = {}
        self.rapid_directions: dict[str, int] = {}

    def configure(self, config: dict[str, SensorWake], *, reset_channels: set[str]) -> None:
        changed = reset_channels | {channel for channel in config if self.config.get(channel) != config[channel]}
        self.config = config
        for channel in changed:
            self.rapid_directions.pop(channel, None)
            if self.pending is not None:
                self.pending["samples"].pop(channel, None)
        if self.pending is not None and not self.pending["samples"]:
            self.pending = None

    def observe(self, report: dict[str, Any] | None, *, now: float) -> None:
        if report is None:
            self.pending = None
            self.rapid_directions.clear()
            self.flush(now=now)
            return
        for sample in report["samples"]:
            channel = sample["channel_id"]
            direction = None
            if (self.config[channel].enabled and sample["status"] == "succeeded"
                    and sample["payload"]["change"]["pattern"] == "rapid_change"):
                direction = 1 if sample["payload"]["change"]["delta"] > 0 else -1
                if direction != self.rapid_directions.get(channel):
                    if self.pending is None:
                        self.pending = {"client_id": report["client_id"], "sensor_source_id": report["sensor_source_id"],
                                        "samples": {}}
                    self.pending["samples"][channel] = deepcopy(sample)
            if direction is None:
                self.rapid_directions.pop(channel, None)
            else:
                self.rapid_directions[channel] = direction
        self.flush(now=now)

    def flush(self, *, now: float) -> None:
        if self.future is not None and self.future.done():
            self.future.result()
            self.future = None
        if self.pending is None or self.future is not None:
            return
        ready = {channel: sample for channel, sample in self.pending["samples"].items()
                 if channel not in self.last_started
                 or now - self.last_started[channel] >= self.config[channel].min_interval_seconds}
        if not ready:
            return
        event = {**self.pending, "samples": list(ready.values())}
        timeout = max(self.config[channel].request_timeout_seconds for channel in ready)
        for channel in ready:
            del self.pending["samples"][channel]
            self.last_started[channel] = now
        if not self.pending["samples"]:
            self.pending = None
        self.future = self.executor.submit(self.send, event, timeout)

    def close(self) -> None:
        self.executor.shutdown(wait=True, cancel_futures=True)
        if self.future is not None:
            self.future.result()
