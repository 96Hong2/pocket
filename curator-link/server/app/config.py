from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str
    # 링크를 요청하는 쪽의 키와 발급 작업자의 키를 나눈다. 한쪽이 새도 다른 쪽 일은 못 한다.
    api_key: str = Field(min_length=32)
    worker_key: str = Field(min_length=32)
    # 새로 발급하는 상품 수의 24시간 상한. 키가 새도 29CM 계정에 요청이 쏟아지지 않게 한다.
    daily_limit: int = 100
    # 발급이 끝나기를 기다렸다가 바로 답하는 시간. 넘기면 202 를 주고 나중에 조회하게 한다.
    wait_seconds: float = 25.0
