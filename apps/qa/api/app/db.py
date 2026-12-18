import asyncio
from contextlib import asynccontextmanager

import psycopg

from app.errors import Error


async def one(conn, query, params=()):
    return await (await conn.execute(query, params)).fetchone()


async def many(conn, query, params=()):
    return await (await conn.execute(query, params)).fetchall()


@asynccontextmanager
async def access_timeout():
    try:
        async with asyncio.timeout(2):
            yield
    except (psycopg.Error, OSError):
        raise Error("access_unavailable") from None


async def access_row(pool, query, params):
    async with access_timeout(), pool.connection() as conn:
        return await one(conn, query, params)
