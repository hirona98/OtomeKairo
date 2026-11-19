from __future__ import annotations

from collections import deque
import math
from typing import Any

from .config import ChangeDetection

# Fixed tolerance for acquisition delays and comparison sample age.
MAX_SAMPLE_DELAY_SECONDS = 30.0


class ChangeTracker:
    """Keep only each channel's comparison window and its preceding anchor."""

    def __init__(self, config: ChangeDetection):
        self.config = config
        self.history: dict[str, deque[tuple[float | int, float]]] = {}

    def reset(self) -> None:
        self.history.clear()

    def configure(self, config: ChangeDetection) -> set[str]:
        changed = self.config.channels.keys() - config.channels.keys()
        changed.update(channel for channel, threshold in config.channels.items()
                       if self.config.poll_interval_seconds != config.poll_interval_seconds
                       or self.config.channels.get(channel) != threshold)
        for channel in changed:
            self.history.pop(channel, None)
        self.config = config
        return changed

    def annotate(self, samples: list[dict[str, Any]], *, now: float) -> None:
        tolerance = self.config.poll_interval_seconds + MAX_SAMPLE_DELAY_SECONDS
        for sample in samples:
            channel = sample["channel_id"]
            if sample["status"] != "succeeded":
                self.history.pop(channel, None)
                continue
            value = sample["payload"]["value"]
            threshold = self.config.channels[channel]
            history = self.history.setdefault(channel, deque())
            if history and not 0 < now - history[-1][1] <= tolerance:
                history.clear()
            cutoff = now - threshold.comparison_interval_seconds
            # Keep the surrounding samples for the requested comparison time.
            while len(history) > 1 and history[1][1] <= cutoff:
                history.popleft()
            change = {"pattern": "initial", "previous_value": None, "delta": None, "elapsed_seconds": None}
            if history and history[0][1] <= cutoff:
                reference = history[0]
                if len(history) > 1 and history[1][1] - cutoff < cutoff - reference[1]:
                    reference = history[1]
                old_value, old_time = reference
                elapsed = now - old_time
                if abs(elapsed - threshold.comparison_interval_seconds) <= tolerance:
                    delta = value - old_value
                    magnitude = abs(delta)
                    steady = magnitude <= threshold.steady_delta or math.isclose(magnitude, threshold.steady_delta, abs_tol=1e-9)
                    rapid = magnitude >= threshold.rapid_delta or math.isclose(magnitude, threshold.rapid_delta, abs_tol=1e-9)
                    pattern = "steady" if steady else "rapid_change" if rapid else "changing"
                    change = {"pattern": pattern, "previous_value": old_value,
                              "delta": delta, "elapsed_seconds": elapsed}
            sample["payload"]["change"] = change
            history.append((value, now))
