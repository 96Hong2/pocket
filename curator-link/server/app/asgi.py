from app.config import Settings
from app.main import create_app

app = create_app(Settings())  # type: ignore[call-arg]  # 값은 환경변수에서 읽는다
