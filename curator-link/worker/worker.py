#!/usr/bin/env python3
"""대기 중인 상품을 서버에서 가져와 전용 크롬으로 제휴 링크를 발급하고, 결과를 서버와 사용자에게 알린다.

launchd 가 늘 띄워 둔다(install.sh). 전용 크롬에는 큐레이터 계정으로 로그인해 둔다(login.sh).
설정은 ~/.config/pocket/curator-link.env 에서 읽는다. macOS 기본 파이썬만으로 돈다.
"""

import json
import logging
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from chrome import Chrome

CONFIG = Path.home() / ".config/pocket/curator-link.env"
SCRIPT = Path(__file__).with_name("issue_link.js")
POLL_SECONDS = 5
# 서버나 네트워크가 끊겼을 때 이 간격까지 늘려 가며 다시 붙는다.
MAX_BACKOFF_SECONDS = 120
CHROME_CHECK_SECONDS = 30
LOGIN_GRACE_CHECKS = 10

FAILURE_TEXT = {
    "product_not_found": "29CM 에 없는 상품입니다.",
    "login_required": "29CM 로그인이 풀렸습니다. Mac 터미널에서 ~/.local/share/curator-link/login.sh 를 실행해 "
    "열리는 크롬 창에서 로그인한 뒤, 링크를 다시 요청해 주세요.",
    "not_curator": "전용 크롬에 로그인된 29CM 계정이 큐레이터가 아닙니다.",
    "http_401": "29CM 로그인이 만료된 것 같습니다. Mac 터미널에서 ~/.local/share/curator-link/login.sh 를 "
    "실행해 다시 로그인한 뒤, 링크를 다시 요청해 주세요.",
    "blocked": "29CM 이 전용 크롬의 접속을 막았습니다.",
}

log = logging.getLogger("curator-link")


def load_config():
    values = {}
    for line in CONFIG.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def call(config, path, body=None):
    request = urllib.request.Request(
        config["API_BASE"] + path,
        data=json.dumps(body or {}).encode(),
        headers={
            "X-API-Key": config["WORKER_KEY"],
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read()
    return json.loads(body) if body else None


def issue(product_id):
    """전용 크롬으로 상품 페이지를 열어 링크를 발급받는다. 크롬이 뜨지 않거나 답하지 않으면 None."""
    page = f"https://www.29cm.co.kr/products/{int(product_id)}"
    try:
        with Chrome() as chrome:
            result = chrome.run(page, SCRIPT.read_text())
            # 1시간짜리 로그인 정보다. 만료된 것이라도 남아 있으면 29CM 이 페이지에서 새것으로 바꿔 준다.
            # 아예 지워진 채로 페이지를 열었을 때는 로그인이 풀렸다.
            chrome.keep_cookie(".29cm.co.kr", "access_token")
            return result
    except Exception as error:  # 무엇이 잘못됐든 상품을 붙든 채 죽지 않는다
        log.warning("크롬으로 발급하지 못함: %s", error or type(error).__name__)
        return None


def chrome_alive():
    try:
        with Chrome():
            return True
    except Exception:
        return False


def report(config, product_id, result):
    """발급은 다시 하지 않고 보고만 되풀이한다. 서버가 거절한 것(4xx)은 되풀이해도 같다."""
    for wait in (2, 5, 15, 30, None):
        try:
            return call(config, f"/worker/links/{product_id}/result", result)
        except urllib.error.HTTPError as error:
            if error.code < 500 or wait is None:
                raise
        except OSError:
            if wait is None:
                raise
        time.sleep(wait)


def wait_for_chrome(config):
    """전용 크롬이 뜨지 않는 동안에는 새 일을 가져오지 않는다. 대기열은 서버에 그대로 쌓인다."""
    # 로그인하느라 창을 잠깐 띄운 것이면 알리지 않는다.
    for _ in range(LOGIN_GRACE_CHECKS):
        time.sleep(CHROME_CHECK_SECONDS)
        if chrome_alive():
            return
    notify(
        config,
        "⚠️ 29CM 제휴 링크 발급이 멈췄습니다\n\n"
        "Mac 에서 발급 전용 크롬이 실행되지 않습니다. 전용 크롬 창이 열려 있으면 종료(Command+Q)해 주세요. "
        "다시 실행되면 밀린 요청부터 이어서 발급합니다.",
    )
    while not chrome_alive():
        time.sleep(CHROME_CHECK_SECONDS)
    log.info("크롬이 다시 응답함")


def notify(config, text):
    command = os.path.expanduser(config.get("NOTIFY_COMMAND", ""))
    if not command:
        return
    for _ in range(3):
        try:
            sent = subprocess.run([command, text], capture_output=True, text=True, timeout=30)
            if "msg ok" in sent.stdout:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
        time.sleep(5)
    log.error("알림을 보내지 못함")


def message_for(product_id, row, error):
    page = f"https://www.29cm.co.kr/products/{product_id}"
    if row["status"] == "done":
        return f"🔗 29CM 제휴 링크 발급\n\n{row['productName'] or product_id}\n{row['link']}\n\n상품: {page}"
    reason = FAILURE_TEXT.get(error, f"세 번 시도했지만 받지 못했습니다({error}).")
    return f"⚠️ 29CM 제휴 링크 발급 실패\n\n{reason}\n\n상품: {page}"


def work_once(config):
    """대기 중인 상품 하나를 처리한다. 처리할 것이 없었으면 False."""
    product_id = call(config, "/worker/claim")["productId"]
    if product_id is None:
        return False
    result = issue(product_id)
    if result is None:
        # 이 상품 때문인지 크롬이 안 뜨는 것인지 가른다. 안 뜨는 것이면 이 상품의 실패로 세지 않는다.
        if not chrome_alive():
            call(config, f"/worker/links/{product_id}/release")
            wait_for_chrome(config)
            return True
        result = {"error": "no_result"}
    if result.get("name"):
        result["name"] = result["name"][:300]
    row = report(config, product_id, result)
    log.info("상품 %s: %s %s", product_id, row["status"], result.get("error", ""))
    # 서버가 결과를 받아 적은 다음에 알린다. 다시 시도할 실패(pending)는 알리지 않는다.
    if row["status"] in ("done", "failed"):
        notify(config, message_for(product_id, row, result.get("error")))
    return True


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # 발급 중에 멈추라고 하면 크롬부터 정상 종료한다. 그냥 죽으면 새로 받은 로그인 정보를 잃는다.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    config = load_config()
    log.info("시작: %s", config["API_BASE"])
    backoff = POLL_SECONDS
    while True:
        try:
            worked = work_once(config)
            backoff = POLL_SECONDS
            if not worked:
                time.sleep(POLL_SECONDS)
        except (urllib.error.URLError, OSError, ValueError) as error:
            log.warning("서버와 통신 실패, %s초 뒤 다시: %s", backoff, error)
            time.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
        except Exception:
            log.exception("예상 못 한 오류, %s초 뒤 다시", MAX_BACKOFF_SECONDS)
            time.sleep(MAX_BACKOFF_SECONDS)


if __name__ == "__main__":
    main()
