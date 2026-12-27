"""The circuit breaker: stops us asking a provider that keeps failing. Prasoon writes this."""
import time

MAX_FAILURES = 3  # this many failed messages in a row, and the provider gets a rest
REST = 30  # seconds

now = time.monotonic  # a clock that only counts forward, in seconds


# shortcut: each server copy remembers this by itself, move it to Redis when we run two copies
class Breaker:
    """One per provider. It remembers how the last messages went."""

    def __init__(self):
        self.failures = 0
        self.rest_until = 0

    def failed(self):
        """The provider just failed."""
        self.failures = self.failures + 1
        self.rest_until = now() + REST

    def worked(self):
        """The provider just answered."""
        self.failures = 0

    def allow(self):
        """May we ask this provider now? True or False."""
        if self.failures < MAX_FAILURES:
            return True
        if now() < self.rest_until:
            return False
        self.rest_until = now() + REST
        return True

    def state(self):
        """For the dashboard."""
        if self.failures < MAX_FAILURES:
            return "working"
        return "resting" if now() < self.rest_until else "about to be tested"
