from datetime import datetime, timezone


def _utc(epoch) -> datetime | None:
    """Epoch seconds (a number or numeric text) as a naive UTC datetime, or None if it is missing or garbage."""
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


async def is_message_processed(message_id: str) -> bool:
    from app.db import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT 1 FROM dbo.processed_messages WHERE message_id = ?", (message_id,)
        )
        return await cur.fetchone() is not None


async def mark_message_processed(
    message_id: str, sent_at=None, received_at=None, input_type: str | None = None
) -> None:
    """Remember that this message is done. sent_at is Meta's timestamp and received_at is when our webhook got it
    (both epoch seconds); with input_type they are the timing trail described in sql/schema.sql."""
    from app.db import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn, conn.cursor() as cur:
        try:
            await cur.execute(
                "INSERT INTO dbo.processed_messages (message_id, sent_at, received_at, input_type) VALUES (?, ?, ?, ?)",
                (message_id, _utc(sent_at), _utc(received_at), (input_type or None)),
            )
            return
        except Exception:
            pass
        try:
            # The new columns are missing (schema not applied yet) or the row already exists. The duplicate guard
            # is what matters most, so fall back to the plain insert; for an existing row this is a no-op again.
            await cur.execute(
                "INSERT INTO dbo.processed_messages (message_id) VALUES (?)", (message_id,)
            )
        except Exception:
            # Already present (e.g. a retried job) -- this table only needs to be a no-op the second time.
            pass
