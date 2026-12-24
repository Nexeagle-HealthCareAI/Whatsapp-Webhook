"""dbo.llm_call_log: one row per LLM gateway call (see sql/schema.sql). Written by app/llm/trace_store.py."""


async def insert_llm_call_logs(rows: list[tuple]) -> None:
    """rows: (origin, task, ok, provider, model, fell_back, total_ms, attempts_json) each."""
    from app.db import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn, conn.cursor() as cur:
        for row in rows:
            await cur.execute(
                """
                INSERT INTO dbo.llm_call_log (origin, task, ok, provider, model, fell_back, total_ms, attempts_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                row,
            )


async def fetch_recent_calls(hours: int, limit: int) -> list[tuple]:
    """Slim rows of the last `hours` hours, newest first, at most `limit` (the caller adds one to detect a cut-off).

    Returns (created_at, task, ok, provider, fell_back, total_ms, attempts_json). Read only, always bounded by time and count.
    """
    from app.db import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn, conn.cursor() as cur:
        await cur.execute(
            """
            SELECT TOP (?) created_at, task, ok, provider, fell_back, total_ms, attempts_json
            FROM dbo.llm_call_log
            WHERE created_at >= DATEADD(hour, -?, SYSUTCDATETIME())
            ORDER BY created_at DESC;
            """,
            (limit, hours),
        )
        return [tuple(r) for r in await cur.fetchall()]
