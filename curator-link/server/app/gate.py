"""요청이 앱에 닿기 전에 키, 호출 횟수, 본문 크기를 확인하고, 요청마다 기록을 한 줄 남긴다."""

import hmac
import json
import logging
import time
from collections import deque

from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_BODY_BYTES = 8 * 1024
WORKER = "worker"

log = logging.getLogger("curator-link.request")


class Gate:
    """`/health` 말고는 모두 키가 있어야 한다. 새로 만든 경로도 따로 적지 않으면 막힌다.

    FastAPI 의 의존성은 본문을 다 읽고 푼 뒤에 돈다. 거기서 키를 보면 키 없는 사람도
    수십 MB 본문을 메모리에 올려 작은 인스턴스를 죽일 수 있다.

    키는 Authorization 헤더로 받지 않는다. Cloud Run 앞단이 그 헤더를 구글 인증으로 읽어,
    우리 서버에 닿기도 전에 401 로 끊을 때가 있다.
    """

    def __init__(
        self, app: ASGIApp, api_keys: dict[str, str], worker_key: str, per_minute: int
    ) -> None:
        self._app = app
        self._api_keys = {name: key.encode() for name, key in api_keys.items()}
        self._worker_keys = {WORKER: worker_key.encode()}
        self._per_minute = per_minute
        # 인스턴스를 하나만 띄우므로 메모리에서 세도 된다.
        self._recent: dict[str, deque[float]] = {name: deque() for name in api_keys}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] == "/health":
            await self._app(scope, receive, send)
            return

        started = time.monotonic()
        headers = dict(scope["headers"])
        status = 500  # 답을 시작하지 못하고 끝나면 이 값이 남는다

        async def watched_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        async def refuse(code: int, detail: str, retry_after: int | None = None) -> None:
            extra = {"Retry-After": str(retry_after)} if retry_after else None
            await JSONResponse({"detail": detail}, code, extra)(scope, receive, watched_send)

        caller = self._caller(scope["path"], headers.get(b"x-api-key", b""))
        blocked = None
        try:
            if caller is None:
                blocked = "wrong_key" if b"x-api-key" in headers else "no_key"
                await refuse(401, "API 키를 확인해 주세요.")
            elif wait := self._seconds_to_wait(caller):
                blocked = "too_many_requests"
                await refuse(429, f"요청이 너무 많습니다. {wait}초 뒤 다시 요청해 주세요.", wait)
            elif (body := await _read_body(receive)) is None:
                blocked = "body_too_large"
                await refuse(413, "요청 본문이 너무 큽니다.")
            else:
                await self._app(scope, _replay(body, receive), watched_send)
        except ClientDisconnect:
            status = 499  # 보낸 쪽이 먼저 끊었다. 답할 곳이 없다
        finally:
            # 작업자가 5초마다 새 요청을 확인하는 것은 남기지 않는다. 남겨야 할 기록이 묻힌다.
            if not (scope["path"] == "/worker/claim" and status == 200):
                _write_log(scope, headers, caller, blocked, status, time.monotonic() - started)

    def _caller(self, path: str, given: bytes) -> str | None:
        keys = self._worker_keys if path.startswith("/worker/") else self._api_keys
        matched = [name for name, key in keys.items() if hmac.compare_digest(given, key)]
        return matched[0] if matched else None

    def _seconds_to_wait(self, caller: str) -> int:
        """최근 1분의 호출이 상한에 닿았으면 몇 초 기다려야 하는지, 아니면 0."""
        recent = self._recent.get(caller)
        if recent is None:
            return 0
        now = time.monotonic()
        while recent and now - recent[0] >= 60:
            recent.popleft()
        if len(recent) >= self._per_minute:
            return int(60 - (now - recent[0])) + 1
        recent.append(now)
        return 0


async def _read_body(receive: Receive) -> bytes | None:
    """본문을 읽는다. 상한을 넘으면 나머지를 읽지 않고 None. 받다가 끊기면 ClientDisconnect."""
    body = b""
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise ClientDisconnect
        chunk: bytes = message.get("body", b"")
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            return None
        if not message.get("more_body", False):
            return body


def _replay(body: bytes, receive: Receive) -> Receive:
    """이미 읽은 본문을 앱에 한 번 건네고, 그다음부터는 원래 연결에 잇는다."""
    given = False

    async def replayed() -> Message:
        nonlocal given
        if given:
            return await receive()
        given = True
        return {"type": "http.request", "body": body, "more_body": False}

    return replayed


def _write_log(
    scope: Scope,
    headers: dict[bytes, bytes],
    caller: str | None,
    blocked: str | None,
    status: int,
    seconds: float,
) -> None:
    """Cloud Logging 이 항목별로 읽는 JSON 한 줄. 키, 본문, 주소의 ? 뒤는 남기지 않는다."""
    severity = "ERROR" if status >= 500 else "WARNING" if blocked else "INFO"
    # 구글 앞단이 실제 접속 주소를 맨 뒤에 붙인다. 앞쪽 값은 보낸 사람이 지어낼 수 있다.
    ip = headers.get(b"x-forwarded-for", b"").decode("latin-1").rsplit(",", 1)[-1].strip()
    path = scope["path"][:200]
    entry = {
        "severity": severity,
        "message": f"{scope['method']} {path} {status} {caller or '-'} {blocked or ''}".strip(),
        "event": "request",
        "caller": caller,
        "blocked": blocked,
        "status": status,
        "method": scope["method"],
        "path": path,
        "productId": scope.get("state", {}).get("product_id"),
        "ip": ip[:64] or None,
        "userAgent": headers.get(b"user-agent", b"").decode("latin-1")[:200] or None,
        "ms": round(seconds * 1000),
    }
    log.log(logging.getLevelName(severity), json.dumps(entry, ensure_ascii=False))
