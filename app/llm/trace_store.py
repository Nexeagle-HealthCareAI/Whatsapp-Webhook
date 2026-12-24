"""
A trace sink that saves every gateway call to dbo.llm_call_log (our own store, LLD Q4).

It never slows or breaks a patient's message:
  - record() only puts one tuple on an in-memory queue (no I/O, no await).
  - a background task writes the queue to SQL Server in small batches.
  - a full queue drops the row and counts it; a failed write drops that batch and logs a warning.
So the table is best-effort: under an outage or overload it can miss rows, and `dropped` / `failed_rows`
say how many. What is stored is timings, providers, models and error kinds, never message text or
phone numbers.

Off by default. Turned on with LLM_CALL_LOG=1 (GitHub Actions variable of the same name), and only
records while LLM_GATEWAY_MODE is shadow or on, because that is the only time the gateway is called.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable

from app.llm.trace import CallTrace, register

logger = logging.getLogger("llm_gateway")

Row = tuple
Writer = Callable[[list[Row]], Awaitable[None]]


def to_row(event: CallTrace, origin: str) -> Row:
    attempts = [{"p": a.provider, "ms": a.ms, "err": a.err, "status": a.status} for a in event.attempts]
    return (
        origin[:10], event.task[:30], 1 if event.ok else 0,
        (event.provider or None) and event.provider[:50], (event.model or None) and event.model[:100],
        1 if event.fell_back else 0, int(event.total_ms), json.dumps(attempts),
    )


async def _write_to_sql(rows: list[Row]) -> None:
    from app.db.llm_call_log import insert_llm_call_logs
    await insert_llm_call_logs(rows)


class SqlTraceSink:
    def __init__(self, writer: Writer | None = None, max_queue: int = 5000, batch_size: int = 50, flush_s: float = 2.0):
        self._writer = writer or _write_to_sql
        self._max_queue = max_queue
        self._batch_size = batch_size
        self._flush_s = flush_s
        self._queue: asyncio.Queue | None = None
        self._task: asyncio.Task | None = None
        self.dropped = 0          # rows lost because the queue was full
        self.failed_rows = 0      # rows lost because a write failed
        self.written = 0

    def record(self, event: CallTrace) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return                # no event loop to write from: skip rather than block
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._max_queue)
        try:
            self._queue.put_nowait(to_row(event, _origin()))
        except asyncio.QueueFull:
            self.dropped += 1
            if self.dropped == 1 or self.dropped % 1000 == 0:
                logger.warning("llm call log queue full, %d rows dropped so far", self.dropped)
            return
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._run())

    async def flush(self) -> None:
        """Waits until everything queued so far has been written. For tests and clean shutdown."""
        while self._queue is not None and not self._queue.empty():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0)

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            batch = [await self._queue.get()]
            deadline = loop.time() + self._flush_s
            while len(batch) < self._batch_size:
                left = deadline - loop.time()
                if left <= 0:
                    break
                try:
                    batch.append(await asyncio.wait_for(self._queue.get(), left))
                except asyncio.TimeoutError:
                    break
            try:
                await self._writer(batch)
                self.written += len(batch)
            except Exception:  # noqa: BLE001 - best effort by design
                self.failed_rows += len(batch)
                if self.failed_rows == len(batch) or self.failed_rows % 500 < len(batch):
                    logger.warning("llm call log write failed, %d rows lost so far", self.failed_rows, exc_info=True)


def _origin() -> str:
    from app.llm.gateway import gateway_mode
    return gateway_mode()


_enabled: SqlTraceSink | None = None


def enable_if_configured() -> SqlTraceSink | None:
    """Registers the SQL sink once, when settings.llm_call_log is true. Returns it (or None)."""
    global _enabled
    from app.config import settings
    if _enabled is None and getattr(settings, "llm_call_log", False):
        _enabled = SqlTraceSink()
        register(_enabled)
        logger.info("llm call log: saving every gateway call to dbo.llm_call_log")
    return _enabled
