"""Calendar time for timestamps and monotonic time for elapsed intervals."""
import time


class Clock:
    """System clock. All readings and delays are in seconds."""

    def now(self):
        return time.time()

    def monotonic(self):
        return time.monotonic()

    def sleep(self, seconds):
        if seconds > 0:
            time.sleep(seconds)


class FakeClock(Clock):
    """A manually advanced clock. Assigning to t changes only the Unix timestamp."""

    def __init__(self, start=1_800_000_000.0):
        self.t = float(start)
        self._elapsed = 0.0

    def now(self):
        return self.t

    def monotonic(self):
        return self._elapsed

    def sleep(self, seconds):
        if seconds > 0:
            self.advance(seconds)

    def advance(self, seconds):
        """Advance both readings. A negative step simulates a calendar rollback."""
        self.t += seconds
        if seconds > 0:
            self._elapsed += seconds
