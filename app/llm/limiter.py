"""Per-provider concurrency cap. Non-blocking: when the cap is reached the caller moves on to the
next provider instead of queueing, because a queue wait would eat the message's deadline."""
from __future__ import annotations


class ConcurrencyLimiter:
    def __init__(self, max_concurrency: int | None):
        self.max = max_concurrency
        self.in_flight = 0

    def try_acquire(self) -> bool:
        if self.max is not None and self.in_flight >= self.max:
            return False
        self.in_flight += 1
        return True

    def release(self) -> None:
        self.in_flight = max(0, self.in_flight - 1)
