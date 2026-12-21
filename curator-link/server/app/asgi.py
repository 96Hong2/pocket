import logging
import sys

from app.config import Settings
from app.main import create_app

# 요청 기록은 이미 JSON 한 줄이다. 앞뒤에 아무것도 붙이지 않아야 Cloud Logging 이 항목별로 읽는다.
logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)

app = create_app(Settings())  # type: ignore[call-arg]  # 값은 환경변수에서 읽는다
