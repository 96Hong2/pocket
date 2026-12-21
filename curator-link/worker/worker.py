#!/usr/bin/env python3
"""대기 중인 상품을 서버에서 가져와 Aside 로 제휴 링크를 발급하고, 결과를 서버와 사용자에게 알린다.

29CM 큐레이터 계정으로 로그인된 Mac 에서 launchd 가 늘 띄워 둔다(install.sh).
설정은 ~/.config/pocket/curator-link.env 에서 읽는다. macOS 기본 파이썬만으로 돈다.
"""

import json
import logging
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

CONFIG = Path.home() / ".config/pocket/curator-link.env"
SCRIPT = Path(__file__).with_name("issue_link.js")
POLL_SECONDS = 5
# 서버나 네트워크가 끊겼을 때 이 간격까지 늘려 가며 다시 붙는다.
MAX_BACKOFF_SECONDS = 120
ASIDE_CHECK_SECONDS = 60

FAILURE_TEXT = {
    "product_not_found": "29CM 에 없는 상품입니다.",
    "login_required": "29CM 로그인이 풀렸습니다. Aside 에서 다시 로그인한 뒤 링크를 다시 요청해 주세요.",
    "not_curator": "Aside 에 로그인된 29CM 계정이 큐레이터가 아닙니다.",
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
            "Authorization": "Bearer " + config["WORKER_KEY"],
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read()
    return json.loads(body) if body else None


def run_in_aside(code):
    """Aside 에서 코드를 돌리고 RESULT 줄의 값을 돌려준다. 결과가 없으면 None."""
    try:
        done = subprocess.run(
            ["aside", "repl", "--agent", "other", "--title", "29CM 제휴 링크 발급", "--file", "-"],
            input=code,
            capture_output=True,
            text=True,
            timeout=130,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        log.warning("Aside 실행 실패: %s", type(error).__name__)
        return None
    for line in done.stdout.splitlines():
        if line.startswith("RESULT "):
            return json.loads(line[len("RESULT ") :])
    log.warning("Aside 가 결과를 내지 않음(종료 코드 %s)", done.returncode)
    return None


def aside_alive():
    return run_in_aside("console.log('RESULT true')") is True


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


def wait_for_aside(config):
    """Aside 가 꺼져 있는 동안에는 새 일을 가져오지 않는다. 대기열은 서버에 그대로 쌓인다."""
    notify(
        config,
        "⚠️ 29CM 제휴 링크 발급이 멈췄습니다\n\n"
        "Mac 에서 Aside 가 응답하지 않습니다. Aside 를 켜면 밀린 요청부터 이어서 발급합니다.",
    )
    while not aside_alive():
        time.sleep(ASIDE_CHECK_SECONDS)
    log.info("Aside 가 다시 응답함")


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
    result = run_in_aside(SCRIPT.read_text().replace("__PRODUCT_ID__", str(int(product_id))))
    if result is None:
        # 이 상품 때문인지 Aside 가 꺼진 것인지 가른다. 꺼진 것이면 이 상품의 실패로 세지 않는다.
        if not aside_alive():
            call(config, f"/worker/links/{product_id}/release")
            wait_for_aside(config)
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


if __name__ == "__main__":
    main()
