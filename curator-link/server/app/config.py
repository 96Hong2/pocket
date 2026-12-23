from typing import Annotated

from pydantic import AwareDatetime, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # 값을 빈 칸으로 두면 설정하지 않은 것으로 본다. 해제 기한을 빈 값으로 지워도 서버가 뜬다.
    model_config = SettingsConfigDict(env_ignore_empty=True)

    database_url: str
    # 링크를 요청하는 쪽의 키와 발급 작업자의 키를 나눈다. 한쪽이 새도 다른 쪽 일은 못 한다.
    api_key: str = Field(min_length=32)
    # 쓰는 곳마다 따로 준 키. {"이름": "키"}. 기록에 이름이 남고 한 곳만 골라 차단한다(keys.sh).
    client_keys: dict[str, Annotated[str, Field(min_length=32)]] = {}
    worker_key: str = Field(min_length=32)
    # 새로 발급하는 상품 수의 24시간 상한. 비워 두면 걸지 않는다.
    # 걸어 두면 키가 새도 29CM 계정에 요청이 쏟아지지 않는다.
    daily_limit: int | None = None
    # 이 시각 전까지는 상한을 걸지 않고, 그때까지 발급한 건은 상한에 세지 않는다.
    # 하루만 풀 때 쓴다. 예: 2026-12-23T00:00:00+09:00
    daily_limit_off_until: AwareDatetime | None = None
    # 키 하나가 1분에 부를 수 있는 횟수. 한 곳이 몰아쳐 발급 작업자까지 밀려나지 않게 한다.
    requests_per_minute: int = 30
    # 발급기(Cloud Run)의 주소. 비워 두면 깨우지 않는다.
    issuer_url: str | None = None
    # 발급이 끝나기를 기다렸다가 바로 답하는 시간. 넘기면 202 를 주고 나중에 조회하게 한다.
    wait_seconds: float = 25.0
