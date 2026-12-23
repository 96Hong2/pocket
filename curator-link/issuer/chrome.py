"""발급 전용 크롬을 화면 없이 띄워 페이지를 열고 스크립트를 돌린다. 크롬의 개발자 도구 규약(CDP)을 쓴다.

Cloud Run 의 발급기(issuer.py)와 Mac 의 로그인 도구(mac/)가 같이 쓴다. macOS 기본 파이썬(3.9)에서도 돌아야 한다.
브라우저를 다른 것으로 속이지 않는다. 29CM 이 막으면 그대로 실패한다.
"""

import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path

if sys.platform == "darwin":
    BINARY = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    EXTRA_FLAGS = []
else:
    BINARY = "/usr/bin/google-chrome-stable"
    # 컨테이너에는 크롬의 샌드박스가 쓰는 권한과 넉넉한 /dev/shm 이 없다. 격리는 Cloud Run 이 맡고, 29CM 만 연다.
    EXTRA_FLAGS = ["--no-sandbox", "--disable-dev-shm-usage"]
VIEWPORT = {"width": 1280, "height": 900, "deviceScaleFactor": 0, "mobile": False}
PROFILE = Path.home() / ".local/share/curator-link/chrome"
KEEP_SECONDS = 90 * 24 * 3600


class ChromeError(Exception):
    pass


def in_use():
    """다른 크롬이 이 폴더를 쓰고 있는가. 로그인하려고 창을 띄워 둔 때가 그렇다."""
    try:
        pid = int(os.readlink(PROFILE / "SingletonLock").rsplit("-", 1)[1])
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    return True


class Chrome:
    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.close()

    def start(self):
        if in_use():
            raise ChromeError("전용 크롬 창이 열려 있음")
        self._sent = 0
        self._rest = b""
        self._received = []
        self._process = None
        self._session = None
        self.url = None  # 지금 열어 둔 주소
        # 크롬은 3번으로 듣고 4번으로 답한다. 포트를 열지 않아 다른 프로그램이 끼어들 수 없다.
        # 이 프로세스의 3번은 네트워크 기능이 이미 쓰고 있을 수 있어, 번호는 셸에서 바꾼다.
        listen, self._out = os.pipe()
        self._in, answer = os.pipe()
        try:
            try:
                self._process = subprocess.Popen(
                    [
                        "/bin/bash",
                        "-c",
                        'in=$1 out=$2; shift 2; exec "$@" 3<&"$in" 4>&"$out"',
                        "sh",
                        str(listen),
                        str(answer),
                        BINARY,
                        "--headless=new",
                        f"--user-data-dir={PROFILE}",
                        "--remote-debugging-pipe",
                        "--no-first-run",
                        "--no-default-browser-check",
                        # 29CM 의 로그인 정보는 크롬을 닫으면 지워지는 쿠키다. 이어서 열어야 남는다.
                        "--restore-last-session",
                        "--disable-extensions",
                        "--disable-sync",
                        *EXTRA_FLAGS,
                        "about:blank",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    pass_fds=(listen, answer),
                )
            finally:
                os.close(listen)
                os.close(answer)
            self._call("Browser.getVersion")
        except BaseException:
            # 시작하다 실패하면 닫아 줄 곳이 없다. 남은 크롬이 폴더를 계속 붙잡게 된다.
            self.close()
            raise

    def close(self):
        if self._process:
            # 스스로 닫게 해야 새로 받은 로그인 정보가 디스크에 남는다.
            try:
                self._call("Browser.close", timeout=5)
            except (ChromeError, OSError, ValueError):
                pass
            for stop in (None, self._process.terminate, self._process.kill):
                if stop:
                    stop()
                try:
                    self._process.wait(10)
                    break
                except subprocess.TimeoutExpired:
                    continue
        os.close(self._out)
        os.close(self._in)

    def run(self, url, script, timeout=60):
        """url 을 열고 script 를 돌린 뒤 탭을 비운다."""
        self.open(url)
        value = self.evaluate(script, timeout)
        # 다음에 띄울 때 이 상품 페이지가 다시 열리지 않게 비워 둔다.
        self.url = None
        self._call("Page.navigate", {"url": "about:blank"}, self._session)
        return value

    def open(self, url):
        """새 탭에 url 을 열고 나머지 탭은 닫는다."""
        self.url = None
        self._received.clear()
        restored = [
            target["targetId"]
            for target in self._call("Target.getTargets")["targetInfos"]
            if target["type"] == "page"
        ]
        tab = self._call("Target.createTarget", {"url": "about:blank"})["targetId"]
        for target_id in restored:
            self._call("Target.closeTarget", {"targetId": target_id})
        session = self._call("Target.attachToTarget", {"targetId": tab, "flatten": True})
        session = self._session = session["sessionId"]
        self._call("Page.enable", session=session)
        self._call("Page.setLifecycleEventsEnabled", {"enabled": True}, session)
        # 29CM 은 폭이 좁으면 모바일 화면을 준다. 마지막 창 크기를 물려받지 않게 늘 PC 폭으로 연다.
        self._call("Emulation.setDeviceMetricsOverride", VIEWPORT, session)
        opened = self._call("Page.navigate", {"url": url}, session)
        if opened.get("errorText"):
            raise ChromeError(f"페이지를 열지 못함: {opened['errorText']}")
        loader = opened["loaderId"]
        self._wait(
            lambda m: (
                m.get("method") == "Page.lifecycleEvent"
                and m["params"]["loaderId"] == loader
                and m["params"]["name"] == "DOMContentLoaded"
            ),
            30,
        )
        self.url = url

    def evaluate(self, script, timeout=60):
        """열어 둔 페이지에서 script(식 하나)를 돌려, 그 값(프로미스면 끝난 값)을 돌려준다."""
        self._received.clear()  # 크롬을 오래 켜 두면 쓰지 않는 알림이 쌓인다
        done = self._call(
            "Runtime.evaluate",
            {"expression": script, "awaitPromise": True, "returnByValue": True},
            self._session,
            timeout,
        )
        if "exceptionDetails" in done:
            raise ChromeError(f"스크립트 오류: {done['exceptionDetails'].get('text')}")
        return done["result"].get("value")

    def cookies(self, domain):
        """domain 과 그 아래 주소의 쿠키만 돌려준다. 다른 사이트의 로그인은 섞이지 않는다."""
        found = self._call("Storage.getCookies", timeout=5)["cookies"]
        return [c for c in found if f".{c['domain'].lstrip('.')}".endswith(f".{domain}")]

    def set_cookies(self, cookies):
        """cookies() 가 준 목록을 넣는다. 1시간짜리 로그인 정보는 보관 기간을 늘린다.

        만료된 것이라도 남아 있으면 29CM 이 페이지에서 새것으로 바꿔 준다.
        아예 지워진 채로 페이지를 열었을 때는 로그인이 풀렸다.
        """
        same = ("name", "value", "domain", "path", "secure", "httpOnly", "sameSite")
        same += ("priority", "sourceScheme", "sourcePort", "partitionKey")
        kept = []
        for cookie in cookies:
            entry = {key: cookie[key] for key in same if key in cookie}
            if cookie["name"] == "access_token":
                entry["expires"] = time.time() + KEEP_SECONDS
            elif cookie.get("expires", -1) > 0:
                entry["expires"] = cookie["expires"]
            kept.append(entry)
        self._call("Storage.setCookies", {"cookies": kept}, timeout=5)

    def _call(self, method, params=None, session=None, timeout=30):
        self._sent += 1
        number = self._sent
        message = {"id": number, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        try:
            os.write(self._out, json.dumps(message).encode() + b"\0")
        except OSError:
            raise ChromeError("크롬이 닫혔음") from None
        answer = self._wait(lambda m: m.get("id") == number, timeout)
        if "error" in answer:
            raise ChromeError(f"{method}: {answer['error'].get('message')}")
        return answer["result"]

    def _wait(self, wanted, timeout):
        """원하는 메시지가 올 때까지 읽는다. 먼저 온 것도 모아 두었다가 살핀다."""
        deadline = time.monotonic() + timeout
        while True:
            for message in self._received:
                if wanted(message):
                    self._received.remove(message)
                    return message
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self._in], [], [], left)[0]:
                raise ChromeError("크롬이 제때 답하지 않음")
            chunk = os.read(self._in, 1 << 16)
            if not chunk:
                raise ChromeError("크롬이 닫혔음")
            *lines, self._rest = (self._rest + chunk).split(b"\0")
            self._received += [json.loads(line) for line in lines]
