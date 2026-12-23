"""발급 대기열이자 발급된 링크 보관함.

같은 상품은 29CM 이 늘 같은 링크를 주므로 상품마다 한 줄만 둔다.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from psycopg import AsyncConnection, AsyncCursor
from psycopg.rows import TupleRow, class_row
from psycopg_pool import AsyncConnectionPool

Conn = AsyncConnection[TupleRow]
Pool = AsyncConnectionPool[Conn]

Status = Literal["pending", "processing", "done", "failed"]

MAX_ATTEMPTS = 3

_SCHEMA = """
CREATE TABLE IF NOT EXISTS affiliate_links (
    product_id   bigint PRIMARY KEY,
    status       text NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'processing', 'done', 'failed')),
    product_name text,
    link         text,
    error        text,
    attempts     integer NOT NULL DEFAULT 0,
    requested_at timestamptz NOT NULL DEFAULT now(),
    claimed_at   timestamptz,
    finished_at  timestamptz,
    CHECK (status <> 'done' OR link IS NOT NULL)
)
"""

# 알린 시각. 이 칸이 생기기 전에 끝난 것은 이미 알렸으므로, 칸을 만들 때 한 번만 채운다.
_NOTIFIED_SCHEMA = """
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM information_schema.columns
                   WHERE table_name = 'affiliate_links' AND column_name = 'notified_at') THEN
        ALTER TABLE affiliate_links ADD COLUMN notified_at timestamptz;
        UPDATE affiliate_links SET notified_at = now() WHERE status IN ('done', 'failed');
    END IF;
END $$
"""

# 발급을 새로 시킨 때마다 한 줄. 실패한 상품을 되풀이해 요청하는 것도 하루 상한에 들어간다.
_REQUESTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS issue_requests (
    product_id   bigint NOT NULL,
    requested_at timestamptz NOT NULL DEFAULT now()
)
"""

_COLUMNS = "product_id, status, product_name, link, error"


class DailyLimitExceededError(Exception):
    pass


@dataclass(frozen=True)
class Notice:
    product_id: int
    status: Status
    product_name: str | None
    link: str | None
    error: str | None
    finished_at: datetime


@dataclass(frozen=True)
class LinkRow:
    product_id: int
    status: Status
    product_name: str | None
    link: str | None
    error: str | None


class LinkStore:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    @asynccontextmanager
    async def _rows(self) -> AsyncIterator[tuple[Conn, AsyncCursor[LinkRow]]]:
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=class_row(LinkRow)) as cursor,
        ):
            yield conn, cursor

    async def create_schema(self) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(_SCHEMA)
            await conn.execute(_NOTIFIED_SCHEMA)
            await conn.execute(_REQUESTS_SCHEMA)

    async def get(self, product_id: int) -> LinkRow | None:
        async with self._rows() as (conn, c):
            await c.execute(
                f"SELECT {_COLUMNS} FROM affiliate_links WHERE product_id = %s", (product_id,)
            )
            return await c.fetchone()

    async def request(
        self, product_id: int, daily_limit: int | None, counted_since: datetime | None = None
    ) -> LinkRow:
        """이미 있으면 그대로 돌려주고, 없거나 지난번에 실패했으면 발급 대기로 넣는다.

        daily_limit 이 None 이면 상한을 걸지 않고 요청도 상한 집계에 남기지 않는다.
        나중에 해제 설정을 지워도 풀어 둔 동안의 발급이 다시 세지지 않게 하려는 것이다.
        counted_since 전의 요청은 상한에 세지 않는다.
        """
        async with self._rows() as (conn, c):
            # 상한 계산과 추가 사이에 다른 요청이 끼어들지 못하게 한 줄로 세운다.
            await c.execute("SELECT pg_advisory_xact_lock(29)")
            await c.execute(
                f"SELECT {_COLUMNS} FROM affiliate_links WHERE product_id = %s", (product_id,)
            )
            row = await c.fetchone()
            if row and row.status != "failed":
                return row
            await conn.execute(
                "DELETE FROM issue_requests WHERE requested_at < now() - interval '24 hours'"
            )
            if daily_limit is not None:
                counted = await conn.execute(
                    "SELECT count(*) FROM issue_requests WHERE requested_at >= %s",
                    (counted_since or datetime.min.replace(tzinfo=UTC),),
                )
                counted_row = await counted.fetchone()
                if counted_row and counted_row[0] >= daily_limit:
                    raise DailyLimitExceededError
                await conn.execute(
                    "INSERT INTO issue_requests (product_id) VALUES (%s)", (product_id,)
                )
            await c.execute(
                f"""
                INSERT INTO affiliate_links (product_id) VALUES (%s)
                ON CONFLICT (product_id) DO UPDATE
                    SET status = 'pending', error = NULL, attempts = 0,
                        requested_at = now(), claimed_at = NULL, finished_at = NULL,
                        notified_at = NULL
                RETURNING {_COLUMNS}
                """,
                (product_id,),
            )
            created = await c.fetchone()
            assert created is not None
            return created

    async def claim(self) -> int | None:
        """가장 오래 기다린 상품 하나를 작업자에게 넘긴다.

        작업자가 도중에 죽어 3분 넘게 묶인 것도 다시 넘기되, 횟수를 다 쓰면 실패로 닫는다.
        """
        async with self._pool.connection() as conn:
            await conn.execute(
                """
                UPDATE affiliate_links
                SET status = 'failed', error = 'worker_timeout', finished_at = now()
                WHERE status = 'processing' AND attempts >= %s
                  AND claimed_at < now() - interval '3 minutes'
                """,
                (MAX_ATTEMPTS,),
            )
            result = await conn.execute(
                """
                UPDATE affiliate_links
                SET status = 'processing', claimed_at = now(), attempts = attempts + 1
                WHERE product_id = (
                    SELECT product_id FROM affiliate_links
                    WHERE status = 'pending'
                       OR (status = 'processing' AND claimed_at < now() - interval '3 minutes')
                    ORDER BY requested_at
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING product_id
                """
            )
            row = await result.fetchone()
            return row[0] if row else None

    async def release(self, product_id: int) -> None:
        """작업자가 손도 못 댄 상품을 대기로 돌려놓는다. 시도한 횟수로 치지 않는다."""
        async with self._pool.connection() as conn:
            await conn.execute(
                """
                UPDATE affiliate_links
                SET status = 'pending', claimed_at = NULL, attempts = greatest(attempts - 1, 0)
                WHERE product_id = %s AND status = 'processing'
                """,
                (product_id,),
            )

    async def complete(
        self, product_id: int, link: str, product_name: str | None
    ) -> LinkRow | None:
        async with self._rows() as (conn, c):
            await c.execute(
                f"""
                UPDATE affiliate_links
                SET status = 'done', link = %s, product_name = %s, error = NULL, finished_at = now()
                WHERE product_id = %s
                RETURNING {_COLUMNS}
                """,
                (link, product_name, product_id),
            )
            return await c.fetchone()

    async def fail(self, product_id: int, error: str, retryable: bool) -> LinkRow | None:
        """일시적인 실패는 정한 횟수까지 다시 대기로 돌린다.

        이미 발급된 링크는 실패로 덮지 않는다.
        """
        async with self._rows() as (conn, c):
            await c.execute(
                f"""
                UPDATE affiliate_links
                SET status = CASE WHEN %s AND attempts < %s THEN 'pending' ELSE 'failed' END,
                    error = %s, finished_at = now()
                WHERE product_id = %s AND status <> 'done'
                RETURNING {_COLUMNS}
                """,
                (retryable, MAX_ATTEMPTS, error, product_id),
            )
            return await c.fetchone()

    async def unsent_notices(self) -> list[Notice]:
        """끝났지만 아직 알리지 않은 것. 끝난 차례대로."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=class_row(Notice)) as c,
        ):
            await c.execute(
                f"""
                SELECT {_COLUMNS}, finished_at FROM affiliate_links
                WHERE notified_at IS NULL AND status IN ('done', 'failed')
                ORDER BY finished_at LIMIT 2000
                """
            )
            return await c.fetchall()

    async def mark_notified(self, until: datetime) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                """
                UPDATE affiliate_links SET notified_at = now()
                WHERE notified_at IS NULL AND status IN ('done', 'failed') AND finished_at <= %s
                """,
                (until,),
            )
