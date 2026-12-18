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
