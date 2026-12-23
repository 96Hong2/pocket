"""로그인 전용 크롬의 29CM 쿠키를 구글 시크릿에 올린다. 발급기(issuer/)가 다음 발급 때 읽는다.

29CM 쿠키만 올린다. 같은 크롬에 있는 다른 사이트의 로그인은 올리지 않고, 값은 화면에 보이지 않는다.
"""

import json
import os
import subprocess
import sys

from chrome import Chrome

SECRET = "curator-link-session"

with Chrome() as chrome:
    cookies = chrome.cookies("29cm.co.kr")
if not any(c["name"] == "refresh_token" for c in cookies):
    sys.exit("29CM 로그인이 없다. login.sh 를 --send 없이 실행해 로그인한다.")

project = os.environ.get("POCKET_GCP_PROJECT")
command = ["gcloud", "secrets", "versions", "add", SECRET, "--data-file=-", "--quiet"]
command += ["--project", project] if project else []
sent = subprocess.run(command, input=json.dumps(cookies), capture_output=True, text=True)
if sent.returncode:
    sys.exit(
        f"올리지 못했다. gcloud auth login 을 하고 login.sh --send 를 실행한다.\n{sent.stderr[-300:]}"
    )
print(f"29CM 로그인을 서버에 올렸다(쿠키 {len(cookies)}개).")
