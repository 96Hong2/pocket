#!/usr/bin/env bash
# 이 Mac 에 29CM 로그인 도구를 설치한다. 발급은 Cloud Run 이 하므로 늘 떠 있는 프로그램은 없다.
#   로그인:  ~/.local/share/curator-link/login.sh
set -euo pipefail
cd "$(dirname "$0")"

HOME_DIR="$HOME/.local/share/curator-link"
[[ -d "/Applications/Google Chrome.app" ]] || { echo "구글 크롬이 없다. 먼저 설치한다."; exit 1; }

# 예전에는 이 Mac 이 발급했다. 그 프로그램이 돌고 있으면 끈다.
# 같은 29CM 로그인을 서버와 함께 쓰면 갱신이 엇갈려 로그인이 풀린다.
OLD_AGENT="gui/$(id -u)/com.hong.curator-link"
if launchctl print "$OLD_AGENT" >/dev/null 2>&1; then
  launchctl disable "$OLD_AGENT"
  launchctl bootout "$OLD_AGENT"
  echo "이 Mac 에서 돌던 발급 프로그램을 껐다."
fi

mkdir -p "$HOME_DIR"
cp login.sh send_session.py ../issuer/chrome.py "$HOME_DIR/"
chmod 755 "$HOME_DIR/login.sh"
echo "설치했다. $HOME_DIR/login.sh 로 로그인한다."
