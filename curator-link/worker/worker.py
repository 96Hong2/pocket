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
DIRECT_SCRIPT = Path(__file__).with_name("issue_direct.js")
BUTTON_SCRIPT = Path(__file__).with_name("issue_link.js")
# 링크 발급 API 는 29CM 페이지 안에서만 불린다. 그릴 것이 없는 주소를 열어 둔다.
LIGHT_PAGE = "https://www.29cm.co.kr/robots.txt"
POLL_SECONDS = 5
# 요청은 몰려서 온다. 한 건을 처리한 뒤 얼마 동안은 자주 확인해 다음 요청이 기다리지 않게 한다.
BUSY_POLL_SECONDS = 0.5
BUSY_SECONDS = 60
# 발급을 시작하는 간격. 29CM 계정에 요청이 쏟아지지 않게 하고, 이어서 부르는 쪽이
# 서버의 분당 상한(키마다 30회)에 걸리지 않게 한다.
ISSUE_INTERVAL_SECONDS = 2.1
# 요청이 끊기면 크롬을 닫는다. login.sh 가 이 크롬이 닫히기를 20초까지 기다린다.
CHROME_IDLE_SECONDS = 15
# 서버나 네트워크가 끊겼을 때 이 간격까지 늘려 가며 다시 붙는다.
MAX_BACKOFF_SECONDS = 120
CHROME_CHECK_SECONDS = 30
LOGIN_GRACE_CHECKS = 10
# 발급 결과 알림은 모아 두었다가, 처음 쌓인 뒤 이 시간이 지나면 한 메시지로 보낸다.
# 작업자가 다시 떠도 잃지 않게 파일에 둔다.
NOTICE_BATCH_SECONDS = 20 * 60
NOTICES = Path.home() / ".local/state/curator-link/notices.json"
# 텔레그램 메시지 한 개의 상한(4096자)보다 적게 잡는다. 넘으면 목록을 파일로 붙인다.
MESSAGE_LIMIT = 3500
# 사람이 바로 손써야 하는 실패. 묶음을 기다리지 않고 알리되, 같은 경고는 묶음 간격에 한 번만 보낸다.
URGENT_ERRORS = {"login_required", "http_401"}

FAILURE_TEXT = {
    "product_not_found": "29CM 에 없는 상품입니다.",
    "product_discontinued": "판매가 끝난 상품입니다.",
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


browser = None  # 요청이 이어지는 동안 켜 두는 전용 크롬


def close_browser():
    global browser
    if not browser:
        return
    # 닫는 도중에 멈추라는 신호로 끊기면 새로 받은 로그인 정보를 잃는다. 다 닫은 뒤에 받는다.
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        closing, browser = browser, None
        try:
            keep_login(closing)
        except Exception as error:
            log.warning("로그인 정보의 보관 기간을 늘리지 못함: %s", error)
        closing.close()
    except Exception:
        log.exception("전용 크롬을 닫지 못함")
    finally:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})


def issue(product_id):
    """전용 크롬으로 링크를 발급받는다. 크롬이 뜨지 않거나 답하지 않으면 None."""
    global browser
    while True:
        reused = browser is not None
        try:
            if not reused:
                starting = Chrome()
                starting.start()
                browser = starting
            result = issue_in(browser, int(product_id))
        except Exception as error:  # 무엇이 잘못됐든 상품을 붙든 채 죽지 않는다
            log.warning("크롬으로 발급하지 못함: %s", error or type(error).__name__)
            close_browser()
            if reused:  # 켜 둔 사이에 크롬이 죽었을 수 있다. 새로 띄워 한 번 더 한다
                continue
            return None
        if result.get("error") in URGENT_ERRORS:
            close_browser()  # 사람이 login.sh 로 바로 로그인할 수 있게 비켜 준다
        return result


def issue_in(chrome, product_id):
    if chrome.url != LIGHT_PAGE:
        chrome.open(LIGHT_PAGE)
    result = chrome.evaluate(f"({DIRECT_SCRIPT.read_text()})({product_id})", 20)
    if "fallback" in result:
        log.info("상품 %s: 버튼으로 발급(%s)", product_id, result["fallback"])
        page = f"https://www.29cm.co.kr/products/{product_id}"
        result = chrome.run(page, BUTTON_SCRIPT.read_text())
    keep_login(chrome)
    return result


def keep_login(chrome):
    # 1시간짜리 로그인 정보다. 만료된 것이라도 남아 있으면 29CM 이 페이지에서 새것으로 바꿔 준다.
    # 아예 지워진 채로 페이지를 열었을 때는 로그인이 풀렸다.
    chrome.keep_cookie(".29cm.co.kr", "access_token")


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
    # 로그인하느라 창을 잠깐 띄운 것이면 알리지 않는다. 기다리는 동안에도 모아 둔 알림은 보낸다.
    for _ in range(LOGIN_GRACE_CHECKS):
        time.sleep(CHROME_CHECK_SECONDS)
        flush_safely(config)
        if chrome_alive():
            return
    notify(
        config,
        "⚠️ 29CM 제휴 링크 발급이 멈췄습니다\n\n"
        "Mac 에서 발급 전용 크롬이 실행되지 않습니다. 전용 크롬 창이 열려 있으면 종료(Command+Q)해 주세요. "
        "다시 실행되면 밀린 요청부터 이어서 발급합니다.",
    )
    while not chrome_alive():
        flush_safely(config)
        time.sleep(CHROME_CHECK_SECONDS)
    log.info("크롬이 다시 응답함")


def run_notify(config, args, wanted):
    """알림 명령(tg_send.sh "<글>" [파일])을 세 번까지 돌린다. 출력에 wanted 가 나오면 True.

    알림 명령이 없으면 보낸 것으로 친다.
    """
    command = os.path.expanduser(config.get("NOTIFY_COMMAND", ""))
    if not command:
        return True
    for _ in range(3):
        try:
            sent = subprocess.run([command] + args, capture_output=True, text=True, timeout=60)
            if wanted in sent.stdout:
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
        time.sleep(5)
    log.error("알림을 보내지 못함")
    return False


def notify(config, text):
    return run_notify(config, [text], "msg ok")


def notify_file(config, path):
    """파일만 보낸다. 빈 글은 텔레그램이 거절하고 파일은 따로 보내진다."""
    return run_notify(config, ["", str(path)], "file ok")


def notice_for(product_id, row, error):
    """묶음 알림에 들어갈 한 건."""
    if row["status"] == "done":
        return {"ok": True, "text": f"{row['productName'] or product_id}\n{row['link']}"}
    reason = FAILURE_TEXT.get(error, f"세 번 시도했지만 받지 못했습니다({error}).")
    return {"ok": False, "text": f"{reason}\nhttps://www.29cm.co.kr/products/{product_id}"}


def read_notices():
    try:
        return json.loads(NOTICES.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"since": None, "items": []}
    except ValueError:
        log.error("모아 둔 알림 파일이 깨져 새로 시작함")
        return {"since": None, "items": []}


def write_notices(notices):
    NOTICES.parent.mkdir(parents=True, exist_ok=True)
    temporary = NOTICES.with_suffix(".tmp")
    temporary.write_text(json.dumps(notices, ensure_ascii=False), encoding="utf-8")
    temporary.replace(NOTICES)


def save_notice(notice):
    notices = read_notices()
    notices["since"] = notices["since"] or time.time()
    notices["items"].append(dict(notice, at=time.time()))
    write_notices(notices)


def batch_message(items):
    done = [i for i in items if i["ok"]]
    failed = [i for i in items if not i["ok"]]
    start, end = (time.strftime("%H:%M", time.localtime(i["at"])) for i in (items[0], items[-1]))
    head = f"🔗 29CM 제휴 링크 {len(done)}건 발급" + (f", {len(failed)}건 실패" if failed else "")
    head += f" ({start})" if start == end else f" ({start} ~ {end})"
    body = "\n\n".join(i["text"] for i in done)
    if failed:
        body += ("\n\n" if body else "") + "⚠️ 발급 실패\n\n" + "\n\n".join(i["text"] for i in failed)
    return head, body


def flush_notices(config):
    """모아 둔 알림이 묶음 간격만큼 묵었으면 한 메시지로 보낸다."""
    notices = read_notices()
    if not notices["items"] or time.time() - notices["since"] < NOTICE_BATCH_SECONDS:
        return
    head, body = batch_message(notices["items"])
    if len(head) + len(body) + 2 <= MESSAGE_LIMIT:
        sent = notify(config, f"{head}\n\n{body}")
    else:
        # 목록 파일이 본체다. 파일이 간 다음에 요약 글을 보내, 첨부만 실패해 글이 되풀이되는 일을 막는다.
        attachment = NOTICES.with_name(f"29CM 제휴 링크 {time.strftime('%m%d %H%M')}.txt")
        attachment.write_text(body + "\n", encoding="utf-8")
        sent = notify_file(config, attachment)
        attachment.unlink(missing_ok=True)
        if sent:
            notify(config, f"{head}\n\n목록은 위 파일에 있습니다.")
    if sent:
        NOTICES.unlink(missing_ok=True)
    else:
        # 텔레그램이 안 되면 매 바퀴 붙잡지 않고 다음 묶음 간격에 다시 보낸다.
        notices["since"] = time.time()
        write_notices(notices)


def flush_safely(config):
    """서버나 크롬이 멈춰 있어도 모아 둔 알림은 보낸다. 알림이 잘못돼도 발급은 계속한다."""
    try:
        flush_notices(config)
    except Exception:
        log.exception("모아 둔 알림을 보내지 못함")


last_warning = {}


def warn_now(config, error):
    """로그인이 풀린 것처럼 사람이 손써야 하는 실패는 묶지 않고 바로 알린다."""
    if time.time() - last_warning.get(error, 0) < NOTICE_BATCH_SECONDS:
        return
    if notify(config, f"⚠️ 29CM 제휴 링크 발급 실패\n\n{FAILURE_TEXT[error]}"):
        last_warning[error] = time.time()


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
        error = result.get("error")
        save_notice(notice_for(product_id, row, error))
        if row["status"] == "failed" and error in URGENT_ERRORS:
            warn_now(config, error)
    return True


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # 발급 중에 멈추라고 하면 크롬부터 정상 종료한다. 그냥 죽으면 새로 받은 로그인 정보를 잃는다.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    config = load_config()
    log.info("시작: %s", config["API_BASE"])
    backoff = POLL_SECONDS
    last_worked = float("-inf")
    while True:
        flush_safely(config)
        if time.monotonic() - last_worked > CHROME_IDLE_SECONDS:
            close_browser()
        try:
            started = time.monotonic()
            worked = work_once(config)
            backoff = POLL_SECONDS
            if worked:
                last_worked = time.monotonic()
                time.sleep(max(0, started + ISSUE_INTERVAL_SECONDS - last_worked))
            else:
                busy = time.monotonic() - last_worked < BUSY_SECONDS
                time.sleep(BUSY_POLL_SECONDS if busy else POLL_SECONDS)
        except (urllib.error.URLError, OSError, ValueError) as error:
            log.warning("서버와 통신 실패, %s초 뒤 다시: %s", backoff, error)
            time.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
        except Exception:
            log.exception("예상 못 한 오류, %s초 뒤 다시", MAX_BACKOFF_SECONDS)
            time.sleep(MAX_BACKOFF_SECONDS)


if __name__ == "__main__":
    try:
        main()
    finally:
        close_browser()
