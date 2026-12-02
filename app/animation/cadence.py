"""Monotonic stream deadlines; skip missed slots instead of replaying a burst."""
import math


class FrameCadence:
    def __init__(self):
        self.fps = None
        self.next_at = None
        self.last_at = None

    def reset(self):
        self.fps = self.next_at = self.last_at = None

    def delay(self, now, fps):
        if fps != self.fps:
            self.fps = fps
            self.next_at = None if self.last_at is None else self.last_at + 1 / fps
        return max(0., (self.next_at or now) - now)

    def ready(self, now, fps):
        return self.delay(now, fps) <= 1e-9

    def sent(self, began, finished, fps):
        self.delay(began, fps)
        deadline = began if self.next_at is None else self.next_at
        interval = 1 / fps
        slots = max(1, math.floor((finished - deadline + 1e-9) / interval) + 1)
        self.next_at = deadline + slots * interval
        self.last_at = finished
