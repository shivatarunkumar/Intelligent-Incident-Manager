"""Async Postgres pool and query helpers (plain SQL, rows as dicts)."""

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

_pool: AsyncConnectionPool | None = None


async def open_pool(url: str) -> None:
    global _pool
    # prepare_threshold=None: no server-side prepared statements, so a migration that adds columns (make db-setup)
    # never breaks a running API with "cached plan must not change result type".
    _pool = AsyncConnectionPool(url, min_size=1, max_size=10, open=False,
                                kwargs={"row_factory": dict_row, "autocommit": True, "prepare_threshold": None})  # fmt: skip
    await _pool.open()


async def close_pool() -> None:
    if _pool is not None:
        await _pool.close()


async def fetch_all(sql: str, params=None) -> list:
    async with _pool.connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchall()


async def run_in_transaction(statements: list) -> None:
    """[(sql, params)] in one transaction."""
    async with _pool.connection() as conn:
        async with conn.transaction():
            for sql, params in statements:
                await conn.execute(sql, params)


async def fetch_one(sql: str, params=None):
    async with _pool.connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchone()
