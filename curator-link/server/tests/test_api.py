"""실제 PostgreSQL 에 붙여 요청부터 발급까지의 흐름을 본다. TEST_DATABASE_URL 이 필요하다."""

import asyncio
import os
from collections.abc import AsyncIterator

import psycopg
import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.main import create_app

DATABASE_URL = os.environ["TEST_DATABASE_URL"]
API = {"Authorization": "Bearer " + "a" * 32}
WORKER = {"Authorization": "Bearer " + "w" * 32}
LINK = "https://curator.29cm.co.kr/short-link/goods/abcd1234"


def page(product_id: int) -> dict[str, str]:
    return {"url": f"https://www.29cm.co.kr/products/{product_id}"}


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as conn:
        await conn.execute("DROP TABLE IF EXISTS affiliate_links, issue_requests")
    app = create_app(
        Settings(
            database_url=DATABASE_URL,
            api_key="a" * 32,
            worker_key="w" * 32,
            daily_limit=3,
            wait_seconds=0,
        )
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app), base_url="http://test") as http,
    ):
        yield http


async def claim(client: AsyncClient) -> int | None:
    found: int | None = (await client.post("/worker/claim", headers=WORKER)).json()["productId"]
    return found


async def test_요청하고_발급되면_링크를_돌려준다(client: AsyncClient) -> None:
    first = await client.post("/v1/links", json=page(1), headers=API)
    assert (first.status_code, first.json()["status"]) == (202, "pending")

    assert await claim(client) == 1
    assert await claim(client) is None
    await client.post("/worker/links/1/result", json={"link": LINK, "name": "코트"}, headers=WORKER)

    again = await client.post("/v1/links", json=page(1), headers=API)
    assert (again.status_code, again.json()["link"]) == (200, LINK)
    assert await claim(client) is None


async def test_두_키는_서로의_일을_못_한다(client: AsyncClient) -> None:
    assert (await client.post("/v1/links", json=page(1))).status_code == 401
    assert (await client.post("/v1/links", json=page(1), headers=WORKER)).status_code == 401
    assert (await client.get("/v1/links/1", headers=WORKER)).status_code == 401
    assert (await client.post("/worker/claim", headers=API)).status_code == 401


async def test_키가_없으면_본문을_읽지_않는다(client: AsyncClient) -> None:
    read = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal read
        for _ in range(100):
            read += 1
            yield b"x" * 100_000

    for path in ("/v1/links", "/worker/claim"):
        assert (await client.post(path, content=body())).status_code == 401
    assert read == 0


async def test_작업자가_돌려놓은_상품은_횟수를_쓰지_않고_다시_나온다(
    client: AsyncClient,
) -> None:
    await client.post("/v1/links", json=page(1), headers=API)
    for _ in range(5):
        assert await claim(client) == 1
        assert (await client.post("/worker/links/1/release", headers=WORKER)).status_code == 204
    assert (await client.get("/v1/links/1", headers=API)).json()["status"] == "pending"


async def test_실패한_상품을_되풀이해_요청해도_상한에_걸린다(client: AsyncClient) -> None:
    codes = []
    for _ in range(4):
        codes.append((await client.post("/v1/links", json=page(1), headers=API)).status_code)
        if await claim(client):
            gone = {"error": "product_not_found"}
            await client.post("/worker/links/1/result", json=gone, headers=WORKER)
    assert codes == [202, 202, 202, 429]


async def test_제휴_링크가_아닌_주소는_성공으로_받지_않는다(client: AsyncClient) -> None:
    await client.post("/v1/links", json=page(1), headers=API)
    await claim(client)
    plain = {"link": "https://www.29cm.co.kr/products/1", "name": "코트"}
    row = (await client.post("/worker/links/1/result", json=plain, headers=WORKER)).json()
    assert (row["status"], row["link"]) == ("pending", None)


async def test_일시적인_실패는_세_번까지_다시_하고_요청하면_새로_시작한다(
    client: AsyncClient,
) -> None:
    await client.post("/v1/links", json=page(1), headers=API)
    for expected in ("pending", "pending", "failed"):
        assert await claim(client) == 1
        report = await client.post(
            "/worker/links/1/result", json={"error": "aside_failed"}, headers=WORKER
        )
        assert report.json()["status"] == expected
    assert (await client.get("/v1/links/1", headers=API)).status_code == 502
    assert (await client.post("/v1/links", json=page(1), headers=API)).status_code == 202
    assert await claim(client) == 1


async def test_없는_상품은_바로_404(client: AsyncClient) -> None:
    await client.post("/v1/links", json=page(1), headers=API)
    await claim(client)
    await client.post("/worker/links/1/result", json={"error": "product_not_found"}, headers=WORKER)
    assert (await client.get("/v1/links/1", headers=API)).status_code == 404


async def test_동시에_몰려도_상한을_넘지_않고_한_상품을_두_번_넘기지_않는다(
    client: AsyncClient,
) -> None:
    codes = await asyncio.gather(
        *(client.post("/v1/links", json=page(i), headers=API) for i in range(1, 9))
    )
    assert sorted(c.status_code for c in codes) == [202] * 3 + [429] * 5
    claimed = [c for c in await asyncio.gather(*(claim(client) for _ in range(6))) if c]
    assert len(claimed) == len(set(claimed)) == 3


async def test_상품_주소가_아니면_422(client: AsyncClient) -> None:
    bad = await client.post("/v1/links", json={"url": "https://example.com"}, headers=API)
    assert bad.status_code == 422
