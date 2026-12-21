"""29CM 상품 주소를 받아 큐레이터 제휴 링크를 돌려주는 API.

29CM 은 브라우저가 아닌 접속을 막는다. 그래서 이 서버는 요청을 받아 대기열에 넣고 답하는 일만 하고,
실제 발급은 큐레이터 계정으로 로그인된 Mac 의 작업자(worker/)가 가져가서 한다.
"""

import asyncio
import hmac
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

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


def _require(expected: str) -> Callable[..., None]:
    def check(
        given: Annotated[
            HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))
        ],
    ) -> None:
        if not given or not hmac.compare_digest(given.credentials.encode(), expected.encode()):
            raise HTTPException(401, "API 키를 확인해 주세요.")

    return check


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
    api_key = Depends(_require(settings.api_key))
    worker_key = Depends(_require(settings.worker_key))

    def store(request: Request) -> LinkStore:
        found: LinkStore = request.app.state.store
        return found

    Store = Annotated[LinkStore, Depends(store)]

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/links", dependencies=[api_key])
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

    @app.get("/v1/links/{product_id}", dependencies=[api_key])
    async def read_link(product_id: int, response: Response, links: Store) -> LinkResponse:
        row = await links.get(product_id)
        if row is None:
            raise HTTPException(404, "요청한 적이 없는 상품입니다.")
        return _present(row, response)

    @app.post("/worker/claim", dependencies=[worker_key])
    async def claim(links: Store) -> dict[str, int | None]:
        return {"productId": await links.claim()}

    @app.post("/worker/links/{product_id}/result", dependencies=[worker_key])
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
