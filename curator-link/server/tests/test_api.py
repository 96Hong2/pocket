"""실제 PostgreSQL 에 붙여 요청부터 발급까지의 흐름을 본다. TEST_DATABASE_URL 이 필요하다."""

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.gate import Gate
from app.main import create_app

DATABASE_URL = os.environ["TEST_DATABASE_URL"]
API = {"X-API-Key": "a" * 32}
WORKER = {"X-API-Key": "w" * 32}
CLIENT = {"X-API-Key": "c" * 32}
LINK = "https://curator.29cm.co.kr/short-link/goods/abcd1234"


def page(product_id: int) -> dict[str, str]:
    return {"url": f"https://www.29cm.co.kr/products/{product_id}"}


@asynccontextmanager
async def serve(**overrides: Any) -> AsyncIterator[AsyncClient]:
    settings = Settings(
        database_url=DATABASE_URL,
        api_key="a" * 32,
        client_keys={"blog": "c" * 32},
        worker_key="w" * 32,
        daily_limit=3,
        requests_per_minute=20,
        wait_seconds=0,
    )
    app = create_app(settings.model_copy(update=overrides))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app), base_url="http://test") as http,
    ):
        yield http


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as conn:
        await conn.execute("DROP TABLE IF EXISTS affiliate_links, issue_requests")
    async with serve() as http:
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


async def test_따로_준_키도_링크_요청만_할_수_있다(client: AsyncClient) -> None:
    assert (await client.post("/v1/links", json=page(1), headers=CLIENT)).status_code == 202
    assert (await client.post("/worker/claim", headers=CLIENT)).status_code == 401


async def test_키_없이_열리는_곳은_health_뿐이다(client: AsyncClient) -> None:
    assert (await client.get("/health")).status_code == 200
    for path in ("/", "/.env", "/docs", "/openapi.json", "//v1/links/1", "/health/", "/worker"):
        assert (await client.get(path)).status_code == 401, path


async def test_키가_있어도_큰_본문은_끝까지_읽지_않는다(client: AsyncClient) -> None:
    read = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal read
        for _ in range(100):
            read += 1
            yield b"x" * 5_000

    assert (await client.post("/v1/links", content=body(), headers=API)).status_code == 413
    assert read == 2


async def test_본문을_받다가_끊긴_요청은_실행하지_않는다() -> None:
    ran = False

    async def app(scope: object, receive: object, send: object) -> None:
        nonlocal ran
        ran = True

    messages = iter(
        [
            {"type": "http.request", "body": b"{", "more_body": True},
            {"type": "http.disconnect"},
        ]
    )

    async def receive() -> dict[str, object]:
        return next(messages)

    async def send(message: object) -> None:
        raise AssertionError("끊긴 연결에는 답하지 않는다")

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/worker/links/1/release",
        "headers": [(b"x-api-key", b"w" * 32)],
    }
    await Gate(app, {}, "w" * 32, 20)(scope, receive, send)
    assert not ran


async def test_한_키가_몰아쳐도_다른_키와_작업자는_그대로_쓴다(client: AsyncClient) -> None:
    codes = [(await client.get("/v1/links/1", headers=CLIENT)).status_code for _ in range(21)]
    assert codes == [404] * 20 + [429]
    refused = await client.get("/v1/links/1", headers=CLIENT)
    assert 0 < int(refused.headers["Retry-After"]) <= 61
    assert (await client.get("/v1/links/1", headers=API)).status_code == 404
    for _ in range(30):
        assert (await client.post("/worker/claim", headers=WORKER)).status_code == 200


async def test_요청마다_누가_무엇을_했는지_남기고_키는_남기지_않는다(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="curator-link.request")
    proxy = {"X-Forwarded-For": "1.1.1.1, 203.0.113.7", "User-Agent": "줄\n바꿈".encode()}
    await client.post("/v1/links", json=page(7), headers=CLIENT | proxy)  # type: ignore[arg-type]
    await client.get("/v1/links/7?key=in-query", headers={"X-API-Key": "leaked-guess"})
    await client.get("/.env")
    await client.post("/worker/claim", headers=WORKER)

    lines = [r.getMessage() for r in caplog.records if r.name == "curator-link.request"]
    seen = [json.loads(line) for line in lines]
    assert [(s["caller"], s["blocked"], s["status"], s["severity"]) for s in seen] == [
        ("blog", None, 202, "INFO"),
        (None, "wrong_key", 401, "WARNING"),
        (None, "no_key", 401, "WARNING"),
    ]
    assert (seen[0]["productId"], seen[0]["ip"]) == (7, "203.0.113.7")
    assert all("\n" not in line for line in lines)
    assert not any(s in "".join(lines) for s in ("c" * 32, "leaked-guess", "in-query"))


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


async def ask(http: AsyncClient, ids: range) -> list[int]:
    return [(await http.post("/v1/links", json=page(i), headers=API)).status_code for i in ids]


async def test_한도를_풀어_둔_동안의_발급은_해제_설정을_지운_뒤에도_세지_않는다(
    client: AsyncClient,
) -> None:
    async with serve(daily_limit_off_until=datetime.now(UTC) + timedelta(hours=1)) as off:
        assert await ask(off, range(1, 6)) == [202] * 5
    assert await ask(client, range(6, 10)) == [202, 202, 202, 429]


async def test_한도를_정하지_않으면_막지_않는다(client: AsyncClient) -> None:
    async with serve(daily_limit=None) as free:
        assert await ask(free, range(1, 8)) == [202] * 7


async def test_해제_기한_전의_발급은_기한이_지난_뒤_세지_않는다(client: AsyncClient) -> None:
    assert await ask(client, range(1, 5)) == [202, 202, 202, 429]
    async with serve(daily_limit_off_until=datetime.now(UTC)) as back:
        assert await ask(back, range(5, 9)) == [202, 202, 202, 429]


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
            "/worker/links/1/result", json={"error": "no_result"}, headers=WORKER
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


async def test_알림은_끝난_것만_한_번_나오고_다시_발급하면_또_나온다(client: AsyncClient) -> None:
    async def notices() -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = (await client.post("/worker/notices", headers=WORKER)).json()[
            "items"
        ]
        return items

    await client.post("/v1/links", json=page(1), headers=API)
    await client.post("/v1/links", json=page(2), headers=API)
    assert await notices() == []
    await claim(client)
    gone = {"error": "product_not_found"}
    await client.post("/worker/links/1/result", json=gone, headers=WORKER)
    first = await notices()
    assert [(n["productId"], n["status"], n["error"]) for n in first] == [
        (1, "failed", "product_not_found")
    ]

    # 보내는 사이에 끝난 것은 보낸 것으로 치지 않는다
    await claim(client)
    await client.post("/worker/links/2/result", json={"link": LINK, "name": "코트"}, headers=WORKER)
    until = {"until": first[-1]["finishedAt"]}
    sent = await client.post("/worker/notices/sent", json=until, headers=WORKER)
    assert sent.status_code == 204
    assert [n["productId"] for n in await notices()] == [2]

    await client.post("/v1/links", json=page(1), headers=API)
    await claim(client)
    await client.post("/worker/links/1/result", json=gone, headers=WORKER)
    assert [n["productId"] for n in await notices()] == [2, 1]


async def test_알림_칸이_생기기_전에_끝난_것은_다시_알리지_않는다(client: AsyncClient) -> None:
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as conn:
        await conn.execute("ALTER TABLE affiliate_links DROP COLUMN notified_at")
        await conn.execute(
            "INSERT INTO affiliate_links (product_id, status, link) VALUES (1, 'done', 'x')"
        )
    async with serve() as upgraded:
        assert (await upgraded.post("/worker/notices", headers=WORKER)).json() == {"items": []}


async def test_기다리는_동안_발급기를_깨우고_일하는_중에는_다시_깨우지_않는다(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    woken: list[str] = []

    def post(url: str) -> None:
        woken.append(url)
        time.sleep(0.6)

    monkeypatch.setattr("app.issuer._post", post)
    async with serve(issuer_url="http://issuer", wait_seconds=0.5) as http:
        await asyncio.gather(
            *(http.post("/v1/links", json=page(i), headers=API) for i in range(1, 4))
        )
        assert woken == ["http://issuer"]
        await asyncio.sleep(0.4)
        assert (await http.get("/v1/links/1", headers=API)).status_code == 202
        await asyncio.sleep(0.1)
        assert len(woken) == 2
