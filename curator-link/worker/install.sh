#!/usr/bin/env bash
# 발급 작업자를 이 Mac 에 설치하고 launchd 로 늘 띄워 둔다. 고친 뒤 다시 돌리면 새 코드로 바뀐다.
#   끄기:  launchctl bootout gui/$(id -u)/com.hong.curator-link
#   로그:  ~/.local/state/curator-link/worker.log
set -euo pipefail
cd "$(dirname "$0")"

LABEL=com.hong.curator-link
# 저장소가 아니라 여기로 복사해 돌린다. 브랜치를 바꾸거나 워크트리를 지워도 멈추지 않는다.
HOME_DIR="$HOME/.local/share/curator-link"
STATE_DIR="$HOME/.local/state/curator-link"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
CHROME="/Applications/Google Chrome.app"

[[ -d "$CHROME" ]] || { echo "구글 크롬이 없다. 먼저 설치한다."; exit 1; }
[[ -f "$HOME/.config/pocket/curator-link.env" ]] || {
  echo "~/.config/pocket/curator-link.env 가 없다. 먼저 deploy.sh 를 돌린다."; exit 1; }

mkdir -p "$HOME_DIR" "$STATE_DIR"
cp worker.py chrome.py issue_direct.js issue_link.js login.sh "$HOME_DIR/"

cat > "$PLIST" <<PLIST_XML
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/python3</string><string>$HOME_DIR/worker.py</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>ExitTimeOut</key><integer>40</integer>
  <key>EnvironmentVariables</key><dict>
    <key>HOME</key><string>$HOME</string>
    <key>PATH</key><string>/usr/bin:/bin</string>
  </dict>
  <key>StandardOutPath</key><string>$STATE_DIR/worker.log</string>
  <key>StandardErrorPath</key><string>$STATE_DIR/worker.log</string>
</dict></plist>
PLIST_XML

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
# 앞 작업자가 완전히 내려가기 전에는 다시 올라가지 않는다. 잠깐 기다리며 되풀이한다.
for try in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
  launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null && break
  [[ "$try" == 20 ]] && { echo "launchd 에 올리지 못했다."; exit 1; }
  sleep 2
done
sleep 3
tail -n 3 "$STATE_DIR/worker.log"
[[ -d "$HOME_DIR/chrome" ]] || echo "이어서 29CM 에 로그인한다.  $HOME_DIR/login.sh"
