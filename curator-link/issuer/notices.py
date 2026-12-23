"""텔레그램 알림. 발급 결과는 Cloud Scheduler 가 20분마다 부를 때 모아 한 메시지로 보낸다."""

import json
import os
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

# 텔레그램 메시지 한 개의 상한(4096자)보다 적게 잡는다. 넘으면 목록을 파일로 붙인다.
MESSAGE_LIMIT = 3500
KST = timezone(timedelta(hours=9))

LOGIN_HELP = (
    "29CM 로그인이 풀렸습니다. Mac 터미널에서 ~/.local/share/curator-link/login.sh 를 실행해 "
    "열리는 크롬 창에서 로그인한 뒤, 링크를 다시 요청해 주세요."
)
FAILURE_TEXT = {
    "product_not_found": "29CM 에 없는 상품입니다.",
    "product_discontinued": "판매가 끝난 상품입니다.",
    "login_required": LOGIN_HELP,
    "http_401": LOGIN_HELP,
    "not_curator": "로그인된 29CM 계정이 큐레이터가 아닙니다.",
    "cannot_open": (
        "발급 전용 크롬이 켜지지 않아 발급이 멈췄습니다. 받은 요청은 남아 있고, "
        "크롬이 다시 켜지면 이어서 발급합니다."
    ),
    "blocked": "29CM 이 전용 크롬의 접속을 막았습니다.",
}


def _telegram(method, body, content_type):
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}",
        data=body,
        headers={"Content-Type": content_type},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            response.read()
    except OSError as error:
        # 오류에 봇 토큰이 든 주소가 딸려 기록되지 않게, 종류와 응답 코드만 남긴다.
        code = getattr(error, "code", "")
        raise RuntimeError(f"텔레그램 전송 실패: {type(error).__name__} {code}") from None


def send_text(text):
    body = {"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text}
    _telegram("sendMessage", json.dumps(body).encode(), "application/json")


def send_file(name, content, caption):
    """파일과 설명을 한 요청으로 보낸다. 둘 중 하나만 가는 일이 없다."""
    mark = uuid.uuid4().hex
    parts = "".join(
        f'--{mark}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'
        for key, value in (("chat_id", os.environ["TELEGRAM_CHAT_ID"]), ("caption", caption))
    )
    parts += (
        f'--{mark}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n{content}\r\n--{mark}--\r\n"
    )
    _telegram("sendDocument", parts.encode(), f"multipart/form-data; boundary={mark}")


def _line(item):
    if item["status"] == "done":
        return f"{item['productName'] or item['productId']}\n{item['link']}"
    error = item["error"]
    reason = FAILURE_TEXT.get(error, f"세 번 시도했지만 받지 못했습니다({error}).")
    return f"{reason}\nhttps://www.29cm.co.kr/products/{item['productId']}"


def send_batch(items):
    done = [i for i in items if i["status"] == "done"]
    failed = [i for i in items if i["status"] != "done"]
    start, end = (
        datetime.fromisoformat(i["finishedAt"]).astimezone(KST).strftime("%H:%M")
        for i in (items[0], items[-1])
    )
    head = f"🔗 29CM 제휴 링크 {len(done)}건 발급" + (f", {len(failed)}건 실패" if failed else "")
    head += f" ({start})" if start == end else f" ({start} ~ {end})"
    blocks = [_line(i) for i in done]
    if failed:
        blocks += ["⚠️ 발급 실패"] + [_line(i) for i in failed]
    body = "\n\n".join(blocks)
    if len(head) + len(body) + 2 <= MESSAGE_LIMIT:
        send_text(f"{head}\n\n{body}")
    else:
        now = datetime.now(KST).strftime("%m%d-%H%M")
        send_file(f"29cm-links-{now}.txt", body + "\n", f"{head}\n\n목록은 이 파일에 있습니다.")
