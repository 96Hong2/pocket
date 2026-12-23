"""발급기(../issuer)를 깨운다. 발급기는 밖에서 부를 수 없어, 이 서비스 계정의 구글 토큰을 붙인다."""

import asyncio
import logging
import urllib.parse
import urllib.request

_IDENTITY = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"
)
# 발급기는 한 번에 45초까지 일한다(RUN_SECONDS). 크롬이 뜨는 시간을 더 기다린다.
_TIMEOUT_SECONDS = 90

log = logging.getLogger("curator-link.issuer")


class Issuer:
    """발급기가 일하는 동안에는 다시 부르지 않는다. 발급기가 대기 중인 상품을 모두 처리한다."""

    def __init__(self, url: str | None) -> None:
        self._url = url
        self._running: asyncio.Task[None] | None = None

    def wake(self) -> None:
        if self._url and (self._running is None or self._running.done()):
            self._running = asyncio.create_task(self._run(self._url))

    async def _run(self, url: str) -> None:
        try:
            await asyncio.to_thread(_post, url)
        except OSError as error:
            log.warning("발급기를 부르지 못함: %s", error)
            await asyncio.sleep(1)  # 고장 난 발급기를 쉬지 않고 부르지 않는다


def _post(url: str) -> None:
    query = urllib.parse.urlencode({"audience": url})
    ask = urllib.request.Request(f"{_IDENTITY}?{query}", headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(ask, timeout=5) as response:
        token = response.read().decode()
    run = urllib.request.Request(
        f"{url}/run", data=b"", headers={"Authorization": f"Bearer {token}"}, method="POST"
    )
    with urllib.request.urlopen(run, timeout=_TIMEOUT_SECONDS) as response:
        response.read()
