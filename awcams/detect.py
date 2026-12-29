"""Event detection: a trigger that is cheap to evaluate every poll, and a state machine
that turns a stream of "active / not active" into discrete events.

Two triggers, in order of preference:

* **motion** -- the camera has a Home Assistant motion/occupancy sensor. The camera
  already did the work; reading a state costs nothing.
* **frame_diff** -- it does not. One snapshot every ``diff_interval_s``, reduced to
  32x32 grayscale, compared with the previous one. A mean absolute difference over the
  threshold is "something moved". Consecutive frames are compared (not a fixed
  baseline), so slow light changes across a day never accumulate into an event.
"""
from __future__ import annotations

from typing import Optional

from .media import frame_diff


class EventTracker:
    """``update(active, now)`` -> ``"start"`` | ``"end"`` | None.

    An event starts on the first active poll, stays open while triggers keep arriving,
    and ends after ``quiet_s`` with none -- or at ``max_event_s``, so a sensor stuck "on"
    yields a series of bounded events instead of one that never ends (and never gets a
    summary)."""

    def __init__(self, quiet_s: float = 30.0, max_event_s: float = 300.0):
        self.quiet_s = quiet_s
        self.max_event_s = max_event_s
        self.started: Optional[float] = None
        self.last: Optional[float] = None

    @property
    def open(self) -> bool:
        return self.started is not None

    def update(self, active: bool, now: float) -> Optional[str]:
        if self.started is None:
            if active:
                self.started = self.last = now
                return "start"
            return None
        if active:
            self.last = now
        if now - self.started >= self.max_event_s or now - self.last >= self.quiet_s:
            self.started = self.last = None
            return "end"
        return None


class FrameDiffTrigger:
    def __init__(self, threshold: float = 6.0):
        self.threshold = threshold
        self.prev: Optional[bytes] = None
        self.last_diff = 0.0

    def update(self, sig: Optional[bytes]) -> bool:
        """True when ``sig`` differs from the previous readable frame by the threshold."""
        if sig is None:
            return False
        self.last_diff = frame_diff(self.prev, sig)
        changed = self.prev is not None and self.last_diff >= self.threshold
        self.prev = sig
        return changed
