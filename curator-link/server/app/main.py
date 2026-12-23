"""29CM 상품 주소를 받아 큐레이터 제휴 링크를 돌려주는 API.

29CM 은 브라우저가 아닌 접속을 막는다. 그래서 이 서버는 요청을 받아 대기열에 넣고 답하는 일만 하고,
실제 발급은 큐레이터 계정으로 로그인된 크롬을 띄우는 발급기(../issuer)를 깨워서 시킨다.
"""

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from psycopg_pool import AsyncConnectionPool
from pydantic import AwareDatetime, BaseModel, Field

from app.config import Settings
from app.gate import Gate
from app.issuer import Issuer
from app.product_url import parse_product_id
from app.store import DailyLimitExceededError, LinkRow, LinkStore, Pool

LINK_PREFIX = "https://curator.29cm.co.kr/short-link/goods/"

# 작업자가 보고하는 실패 이유 → (HTTP 코드, 호출한 쪽에 보여 줄 문장)
_FAILURES: dict[str, tuple[int, str]] = {
    "product_not_found": (404, "29CM 에 없는 상품입니다. 상품 주소를 확인해 주세요."),
    "product_discontinued": (404, "29CM 에서 판매가 끝난 상품입니다."),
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


class NoticesSent(BaseModel):
    until: AwareDatetime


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


def create_app(settings: Settings) -> FastAPI:
    issuer = Issuer(settings.issuer_url)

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
    app.add_middleware(
        Gate,
        api_keys={**settings.client_keys, "owner": settings.api_key},
        worker_key=settings.worker_key,
        per_minute=settings.requests_per_minute,
    )

    def store(request: Request) -> LinkStore:
        found: LinkStore = request.app.state.store
        return found

    Store = Annotated[LinkStore, Depends(store)]

    async def issued(row: LinkRow, links: LinkStore, seconds: float) -> LinkRow:
        """발급이 끝나거나 seconds 가 지날 때까지, 발급기를 깨우며 기다린다."""
        deadline = time.monotonic() + seconds
        while row.status in {"pending", "processing"} and time.monotonic() < deadline:
            issuer.wake()
            await asyncio.sleep(0.25)
            row = await links.get(row.product_id) or row
        return row

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/links")
    async def create_link(
        body: LinkRequest, request: Request, response: Response, links: Store
    ) -> LinkResponse:
        product_id = parse_product_id(body.url)
        request.state.product_id = product_id  # 요청 기록에 남긴다
        if product_id is None:
            raise HTTPException(
                422, "29CM 상품 주소를 넣어 주세요. 예: https://www.29cm.co.kr/products/1234567"
            )
        off_until = settings.daily_limit_off_until
        limit = None if off_until and datetime.now(UTC) < off_until else settings.daily_limit
        try:
            row = await links.request(product_id, limit, counted_since=off_until)
        except DailyLimitExceededError:
            raise HTTPException(
                429, f"하루에 새로 발급할 수 있는 {settings.daily_limit}건을 넘었습니다."
            ) from None
        row = await issued(row, links, settings.wait_seconds)
        return _present(row, response)

    @app.get("/v1/links/{product_id}")
    async def read_link(product_id: int, response: Response, links: Store) -> LinkResponse:
        row = await links.get(product_id)
        if row is None:
            raise HTTPException(404, "요청한 적이 없는 상품입니다.")
        # 답을 보내고 나면 이 인스턴스는 멈출 수 있다. 발급기에 요청이 닿을 만큼 기다린다.
        row = await issued(row, links, min(1, settings.wait_seconds))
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

    @app.post("/worker/notices")
    async def notices(links: Store) -> dict[str, list[dict[str, object]]]:
        return {
            "items": [
                {
                    "productId": n.product_id,
                    "status": n.status,
                    "productName": n.product_name,
                    "link": n.link,
                    "error": n.error,
                    "finishedAt": n.finished_at.isoformat(),
                }
                for n in await links.unsent_notices()
            ]
        }

    @app.post("/worker/notices/sent", status_code=204)
    async def notices_sent(body: NoticesSent, links: Store) -> None:
        await links.mark_notified(body.until)

    return app
