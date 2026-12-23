"""대기 중인 상품을 API 서버에서 가져와 전용 크롬으로 제휴 링크를 발급하고 결과를 돌려준다.

밖에서 부를 수 없는 Cloud Run 서비스다. API 서버(server/)가 새 요청을 받으면 /run 을,
Cloud Scheduler 가 20분마다 /notify 를 부른다. 인스턴스 하나가 한 번에 한 요청만 처리한다.
29CM 로그인은 시크릿에 둔 쿠키를 쓴다. 로그인이 풀리면 Mac 에서 mac/login.sh 로 다시 올린다.
"""

import json
import logging
import os
import signal
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import google
import notices
from chrome import Chrome

DIRECT_SCRIPT = Path(__file__).with_name("issue_direct.js")
BUTTON_SCRIPT = Path(__file__).with_name("issue_link.js")
# 링크 발급 API 는 29CM 페이지 안에서만 불린다. 그릴 것이 없는 주소를 열어 둔다.
LIGHT_PAGE = "https://www.29cm.co.kr/robots.txt"
# 발급을 시작하는 간격. 29CM 계정에 요청이 쏟아지지 않게 하고, 이어서 부르는 쪽이
# 서버의 분당 상한(키마다 30회)에 걸리지 않게 한다.
ISSUE_INTERVAL_SECONDS = 2.1
# /run 한 번이 붙잡는 시간. 남은 상품이 있으면 API 서버가 다시 부른다.
RUN_SECONDS = 45
# 사람이 바로 손써야 하는 실패. 묶음을 기다리지 않고 알리되, 같은 경고는 이 간격에 한 번만 보낸다.
URGENT_ERRORS = {"login_required", "http_401"}
WARNING_SECONDS = 20 * 60

log = logging.getLogger("curator-link")
browser = None  # 요청 사이에도 켜 두는 전용 크롬
saved_login = None  # 시크릿에 저장돼 있는 로그인 정보
session_version = 0
last_started = float("-inf")
last_warning = {}


class CannotOpenError(RuntimeError):
    """로그인 정보를 읽지 못했거나 크롬이 뜨지 않는다. 어느 상품을 해도 똑같이 실패한다."""


def call(path, body=None):
    request = urllib.request.Request(
        os.environ["API_BASE"] + path,
        data=json.dumps(body or {}).encode(),
        headers={"X-API-Key": os.environ["WORKER_KEY"], "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        content = response.read()
    return json.loads(content) if content else None


def login_of(cookies):
    return {
        c["name"]: c["value"] for c in cookies if c["name"] in ("access_token", "refresh_token")
    }


def open_browser():
    global browser, saved_login, session_version
    try:
        cookies, version = google.load_session()
        starting = Chrome()
        starting.start()
        try:
            starting.set_cookies(cookies)
        except BaseException:
            starting.close()
            raise
    except Exception as error:
        raise CannotOpenError(f"전용 크롬을 켜지 못함: {error or type(error).__name__}") from error
    browser, saved_login, session_version = starting, login_of(cookies), version


def close_browser():
    global browser
    if browser:
        keep_login()  # 닫으면 저장하지 못한 새 로그인 정보가 사라진다
        closing, browser = browser, None
        try:
            closing.close()
        except Exception:
            log.exception("전용 크롬을 닫지 못함")


def keep_login():
    """29CM 이 로그인 정보를 새것으로 바꿨으면 바로 저장한다. 인스턴스가 사라지면 크롬도 사라진다.

    사람이 더 새 로그인을 올려 두었으면 False. 저장하지 못했으면 다음에 부를 때 다시 저장한다.
    """
    global saved_login, session_version
    try:
        cookies = browser.cookies("29cm.co.kr")
        login = login_of(cookies)
        if "refresh_token" not in login or login == saved_login:
            return True
        browser.set_cookies(cookies)  # 새로 받은 것도 1시간 뒤에 지워지지 않게 한다
        version = google.save_session(cookies, session_version)
        if version is None:
            return False
        saved_login, session_version = login, version
        log.info("29CM 로그인 정보를 새것으로 저장함")
    except Exception as error:
        log.warning("29CM 로그인 정보를 저장하지 못함: %s", error or type(error).__name__)
    return True


def issue(product_id):
    """전용 크롬으로 링크를 발급받는다. 크롬이 도중에 답하지 않으면 None."""
    while True:
        reused = browser is not None
        if not reused:
            open_browser()
        try:
            result = issue_in(browser, int(product_id))
        except Exception as error:  # 무엇이 잘못됐든 상품을 붙든 채 죽지 않는다
            log.warning("크롬으로 발급하지 못함: %s", error or type(error).__name__)
            close_browser()
            if reused:  # 켜 둔 사이에 크롬이 죽었을 수 있다. 새로 띄워 한 번 더 한다
                continue
            return None
        if not keep_login() or result.get("error") in URGENT_ERRORS:
            close_browser()  # 다음에 새로 띄울 때 사람이 올린 로그인을 읽는다
        return result


def report(product_id, result):
    """발급은 다시 하지 않고 보고만 되풀이한다. 서버가 거절한 것(4xx)은 되풀이해도 같다."""
    for wait in (1, 3, None):
        try:
            return call(f"/worker/links/{product_id}/result", result)
        except OSError as error:
            if wait is None or getattr(error, "code", 500) < 500:
                raise
        time.sleep(wait)


def issue_in(chrome, product_id):
    if chrome.url != LIGHT_PAGE:
        chrome.open(LIGHT_PAGE)
    result = chrome.evaluate(f"({DIRECT_SCRIPT.read_text()})({product_id})", 20)
    if "fallback" in result:
        log.info("상품 %s: 버튼으로 발급(%s)", product_id, result["fallback"])
        page = f"https://www.29cm.co.kr/products/{product_id}"
        result = chrome.run(page, BUTTON_SCRIPT.read_text(), 30)
    return result


def warn_now(error):
    """로그인이 풀린 것처럼 사람이 손써야 하는 실패는 묶지 않고 바로 알린다."""
    if time.monotonic() - last_warning.get(error, float("-inf")) < WARNING_SECONDS:
        return
    try:
        notices.send_text(f"⚠️ 29CM 제휴 링크 발급 실패\n\n{notices.FAILURE_TEXT[error]}")
        last_warning[error] = time.monotonic()
    except RuntimeError as failure:
        log.error("경고를 보내지 못함: %s", failure)


def run():
    """대기 중인 상품을 다 처리하거나 정한 시간이 지날 때까지 발급한다."""
    global last_started
    until = time.monotonic() + RUN_SECONDS
    count = 0
    while time.monotonic() < until:
        product_id = call("/worker/claim")["productId"]
        if product_id is None:
            break
        time.sleep(max(0, last_started + ISSUE_INTERVAL_SECONDS - time.monotonic()))
        last_started = time.monotonic()
        try:
            result = issue(product_id) or {"error": "no_result"}
        except CannotOpenError:
            # 이어서 가져오면 대기 중인 상품이 모두 실패로 닫힌다. 돌려놓고 멈춘다.
            call(f"/worker/links/{product_id}/release")
            warn_now("cannot_open")
            raise
        if result.get("name"):
            result["name"] = result["name"][:300]
        row = report(product_id, result)
        log.info("상품 %s: %s %s", product_id, row["status"], result.get("error", ""))
        if row["status"] == "failed" and result.get("error") in URGENT_ERRORS:
            warn_now(result["error"])
        count += 1
    return count


def notify():
    """아직 알리지 않은 결과를 한 메시지로 보낸다. 보낸 다음에 표시해, 실패하면 다시 보낸다.

    답을 기다리지 않고 떠난 요청은 깨워 줄 사람이 없다. 남은 것이 있으면 여기서 먼저 발급한다.
    """
    try:
        run()
    except Exception:
        log.exception("남은 상품을 발급하지 못함")
    if browser:
        keep_login()
    items = call("/worker/notices")["items"]
    if items:
        notices.send_batch(items)
        call("/worker/notices/sent", {"until": items[-1]["finishedAt"]})
    return len(items)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        work = {"/run": run, "/notify": notify}.get(self.path)
        try:
            status, body = (200, {"count": work()}) if work else (404, {})
        except Exception:
            log.exception("%s 실패", self.path)
            status, body = 500, {}
        content = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_):
        pass  # Cloud Run 이 요청마다 기록을 남긴다


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        HTTPServer(("", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
    finally:
        close_browser()


if __name__ == "__main__":
    main()
