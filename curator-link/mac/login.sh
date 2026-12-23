#!/usr/bin/env bash
# 로그인 전용 크롬을 창으로 띄워 29CM 큐레이터 계정으로 로그인하고, 그 로그인을 서버에 올린다.
# 평소 발급에는 이 Mac 이 필요 없다. 처음 한 번과 로그인이 풀렸을 때만 실행한다.
#   login.sh --send   이미 로그인돼 있으면 창을 열지 않고 올리기만 한다
set -euo pipefail

PROFILE="$HOME/.local/share/curator-link/chrome"
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
mkdir -p "$PROFILE"; chmod 700 "$PROFILE"

running() { pgrep -f -- "--user-data-dir=$PROFILE" >/dev/null; }
for _ in $(seq 20); do running || break; sleep 1; done
running && { echo "전용 크롬이 이미 열려 있다. 종료(Command+Q)하고 다시 실행한다."; exit 1; }

# 로그인 정보가 마지막으로 저장된 시각. 값은 읽지 않는다.
saved_at() {
  sqlite3 "file:$PROFILE/Default/Cookies?mode=ro&immutable=1" \
    "select coalesce(max(last_update_utc), 0) from cookies where host_key = '.29cm.co.kr' and name = 'refresh_token'" \
    2>/dev/null || echo 0
}
before="$(saved_at)"
# 29CM 이 만료된 로그인 정보를 지우거나 조회에 실패하면 0 이 된다. 더 새것일 때만 저장된 것이다.
saved() { (( $(saved_at) > before )); }
finish() {
  echo "로그인을 저장했다. 서버에 올린다."
  /usr/bin/python3 -B "$(dirname "$0")/send_session.py"
  exit
}
[[ "${1:-}" == "--send" ]] && finish
"$CHROME" --user-data-dir="$PROFILE" --no-first-run --no-default-browser-check --restore-last-session \
  --disable-extensions --disable-sync "https://www.29cm.co.kr/" >/dev/null 2>&1 &
chrome=$!
echo "열린 크롬 창에서 29CM 에 로그인한다. 저장되면 30초쯤 뒤에 창이 저절로 닫힌다."
while kill -0 "$chrome" 2>/dev/null; do
  if saved; then
    kill "$chrome"; wait "$chrome" 2>/dev/null || true
    finish
  fi
  sleep 2
done
# 저장되기 전에 창을 직접 닫아도 크롬이 닫히면서 저장한다.
saved && finish
echo "로그인하지 않고 창이 닫혔다. 다시 실행한다."; exit 1
