"""29CM 상품 주소를 받아 큐레이터 제휴 링크를 돌려주는 API.

29CM 은 브라우저가 아닌 접속을 막는다. 그래서 이 서버는 요청을 받아 대기열에 넣고 답하는 일만 하고,
실제 발급은 큐레이터 계정으로 로그인된 Mac 의 작업자(worker/)가 가져가서 한다.
"""

import asyncio
import hmac
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import Settings
from app.product_url import parse_product_id
from app.store import DailyLimitExceededError, LinkRow, LinkStore, Pool

LINK_PREFIX = "https://curator.29cm.co.kr/short-link/goods/"

# 작업자가 보고하는 실패 이유 → (HTTP 코드, 호출한 쪽에 보여 줄 문장)
_FAILURES: dict[str, tuple[int, str]] = {
    "product_not_found": (404, "29CM 에 없는 상품입니다. 상품 주소를 확인해 주세요."),
    "login_required": (
        503,
        "29CM 로그인이 풀려 발급하지 못했습니다. 다시 로그인해 주세요.",
    ),
    "not_curator": (503, "로그인된 29CM 계정이 큐레이터가 아닙니다."),
}
_DEFAULT_FAILURE = (502, "29CM 에서 링크를 받지 못했습니다. 잠시 뒤 다시 요청해 주세요.")
_FINAL_ERRORS = frozenset(_FAILURES)


class LinkRequest(BaseModel):
    url: str = Field(max_length=2000)


class LinkResponse(BaseModel):
    productId: int
    status: str
    link: str | None = None
    productName: str | None = None
    message: str | None = None


class WorkerResult(BaseModel):
    link: str | None = Field(default=None, max_length=300)
    name: str | None = Field(default=None, max_length=300)
    error: str | None = Field(default=None, max_length=100)


def _present(row: LinkRow, response: Response) -> LinkResponse:
    message = None
    if row.status == "failed":
        response.status_code, message = _FAILURES.get(row.error or "", _DEFAULT_FAILURE)
    elif row.status != "done":
        response.status_code = 202
        message = "발급 대기 중입니다. GET /v1/links/{productId} 로 다시 조회해 주세요."
    return LinkResponse(
        productId=row.product_id,
        status=row.status if row.status in {"done", "failed"} else "pending",
        link=row.link,
        productName=row.product_name,
        message=message,
    )


class KeyGate:
    """경로 앞머리마다 정해 둔 키를 본문보다 먼저 확인한다.

    FastAPI 의 의존성은 본문을 다 읽고 푼 뒤에 돈다. 거기서 키를 보면 키 없는 사람도
    수십 MB 본문을 메모리에 올려 작은 인스턴스를 죽일 수 있다.

    Authorization 헤더는 쓰지 않는다. Cloud Run 앞단이 그 헤더를 구글 인증으로 읽어,
    우리 서버에 닿기도 전에 401 로 끊을 때가 있다.
    """

    def __init__(self, app: ASGIApp, keys: dict[str, str]) -> None:
        self._app = app
        self._expected = {prefix: key.encode() for prefix, key in keys.items()}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            for prefix, expected in self._expected.items():
                given = dict(scope["headers"]).get(b"x-api-key", b"")
                if scope["path"].startswith(prefix) and not hmac.compare_digest(given, expected):
                    refused = JSONResponse({"detail": "API 키를 확인해 주세요."}, 401)
                    await refused(scope, receive, send)
                    return
        await self._app(scope, receive, send)


def create_app(settings: Settings) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # 포켓과 같은 작은 DB 인스턴스를 쓴다. 연결을 둘까지만 열어 포켓 몫을 남긴다.
        pool: Pool = AsyncConnectionPool(settings.database_url, min_size=1, max_size=2, open=False)
        async with pool:
            app.state.store = LinkStore(pool)
            await app.state.store.create_schema()
            yield

    app = FastAPI(
        title="curator-link", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.add_middleware(KeyGate, keys={"/v1/": settings.api_key, "/worker/": settings.worker_key})

    def store(request: Request) -> LinkStore:
        found: LinkStore = request.app.state.store
        return found

    Store = Annotated[LinkStore, Depends(store)]

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/links")
    async def create_link(body: LinkRequest, response: Response, links: Store) -> LinkResponse:
        product_id = parse_product_id(body.url)
        if product_id is None:
            raise HTTPException(
                422, "29CM 상품 주소를 넣어 주세요. 예: https://www.29cm.co.kr/products/1234567"
            )
        try:
            row = await links.request(product_id, settings.daily_limit)
        except DailyLimitExceededError:
            raise HTTPException(
                429, f"하루에 새로 발급할 수 있는 {settings.daily_limit}건을 넘었습니다."
            ) from None
        deadline = time.monotonic() + settings.wait_seconds
        while row.status in {"pending", "processing"} and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            row = await links.get(product_id) or row
        return _present(row, response)

    @app.get("/v1/links/{product_id}")
    async def read_link(product_id: int, response: Response, links: Store) -> LinkResponse:
        row = await links.get(product_id)
        if row is None:
            raise HTTPException(404, "요청한 적이 없는 상품입니다.")
        return _present(row, response)

    @app.post("/worker/claim")
    async def claim(links: Store) -> dict[str, int | None]:
        return {"productId": await links.claim()}

    @app.post("/worker/links/{product_id}/release", status_code=204)
    async def release(product_id: int, links: Store) -> None:
        await links.release(product_id)

    @app.post("/worker/links/{product_id}/result")
    async def report(product_id: int, body: WorkerResult, links: Store) -> LinkResponse:
        if body.link and body.link.startswith(LINK_PREFIX):
            row = await links.complete(product_id, body.link, body.name)
        else:
            error = body.error or "unexpected_link"
            row = await links.fail(product_id, error, retryable=error not in _FINAL_ERRORS)
        if row is None:
            raise HTTPException(409, "발급을 기다리는 상품이 아닙니다.")
        return _present(row, Response())

    return app
