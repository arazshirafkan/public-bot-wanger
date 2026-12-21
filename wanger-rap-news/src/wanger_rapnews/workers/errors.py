"""How a job handler tells the queue what to do next."""

from __future__ import annotations


class Deferred(Exception):
    """Not now, nothing failed (paused, no destination, a long 429): try again after
    ``delay`` seconds without using up an attempt."""

    def __init__(self, delay: float, reason: str) -> None:
        super().__init__(reason)
        self.delay = delay
        self.reason = reason


class RetryLater(Exception):
    """A failure worth retrying (exponential backoff with jitter; dead after max attempts)."""

    def __init__(self, reason: str, delay: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.delay = delay


class PermanentFailure(Exception):
    """Retrying cannot help: dead letter at once (visible to admins with /failed)."""
