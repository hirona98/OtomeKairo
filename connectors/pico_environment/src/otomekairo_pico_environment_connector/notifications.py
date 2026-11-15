from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from typing import Any, Callable

from .config import SensorWake


class SensorNotifier:
    """One active wake and one pending batch, retaining the latest trigger per channel."""

    def __init__(self, config: SensorWake, send: Callable[[dict[str, Any], SensorWake], None]):
        self.config = config
        self.send = send
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pico-sensor-wake")
        self.future: Future | None = None
        self.pending: dict[str, Any] | None = None
        self.last_started: float | None = None
        self.rapid_directions: dict[str, int] = {}

    def configure(self, config: SensorWake) -> None:
        self.config = config
        self.pending = None
        self.rapid_directions.clear()

    def observe(self, report: dict[str, Any] | None, *, now: float) -> None:
        if self.future is not None and self.future.done():
            self.future.result()
            self.future = None
        if report is None or not self.config.enabled:
            self.pending = None
            self.rapid_directions.clear()
            return
        for sample in report["samples"]:
            channel = sample["channel_id"]
            direction = None
            if sample["status"] == "succeeded" and sample["payload"]["change"]["pattern"] == "rapid_change":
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
        if (self.pending is not None and self.future is None
                and (self.last_started is None or now - self.last_started >= self.config.min_interval_seconds)):
            event = {**self.pending, "samples": list(self.pending["samples"].values())}
            self.pending = None
            self.last_started = now
            self.future = self.executor.submit(self.send, event, self.config)

    def close(self) -> None:
        self.executor.shutdown(wait=True, cancel_futures=True)
        if self.future is not None:
            self.future.result()
