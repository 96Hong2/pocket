"""구글 클라우드 안에서만 되는 일. 서비스 계정의 토큰을 받아 29CM 로그인 정보를 시크릿에 읽고 쓴다."""

import base64
import json
import os
import urllib.request

_METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/"


def _request(url, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read())


def _secret(path, body=None):
    token = _request(_METADATA + "token", headers={"Metadata-Flavor": "Google"})["access_token"]
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    return _request(f"https://secretmanager.googleapis.com/v1/{path}", body, headers)


def load_session():
    """시크릿에 둔 29CM 쿠키 목록. 구글에 저장된 가장 새것을 읽는다."""
    found = _secret(f"{os.environ['SESSION_SECRET']}/versions/latest:access")
    return json.loads(base64.b64decode(found["payload"]["data"]))


def save_session(cookies):
    """새 버전으로 저장하고 앞 버전들은 없앤다. 쓰지 않는 로그인 정보를 쌓아 두지 않는다."""
    secret = os.environ["SESSION_SECRET"]
    data = base64.b64encode(json.dumps(cookies).encode()).decode()
    saved = _secret(f"{secret}:addVersion", {"payload": {"data": data}})["name"]
    listed = _secret(f"{secret}/versions?filter=state:ENABLED&pageSize=50").get("versions", [])
    number = int(saved.rsplit("/", 1)[1])
    for version in listed:
        # 그사이 사람이 새로 로그인해 올린 더 새 버전은 건드리지 않는다.
        if int(version["name"].rsplit("/", 1)[1]) < number:
            _secret(f"{version['name']}:destroy", {})
