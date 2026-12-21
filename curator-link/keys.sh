#!/usr/bin/env bash
# 제휴 링크 API 의 키를 쓰는 곳마다 따로 발급하고 차단한다. 요청 기록에 이 이름이 남는다.
#
#   ./curator-link/keys.sh add blog      # 새 키를 만들어 이 Mac 의 파일에 저장하고 서버에 반영한다
#   ./curator-link/keys.sh remove blog   # 이 키만 차단한다
#   ./curator-link/keys.sh list
set -euo pipefail

PROJECT="${POCKET_GCP_PROJECT:-$(gcloud config get-value project 2>/dev/null)}"
REGION="${POCKET_GCP_REGION:-asia-northeast3}"
SERVICE=curator-link
SECRET=curator-link-client-keys
KEY_DIR="$HOME/.config/pocket/curator-link-keys"
export CLOUDSDK_CORE_PROJECT="$PROJECT"

action="${1:-}"; name="${2:-}"
case "$action" in
  list) ;;
  add | remove)
    [[ "$name" =~ ^[a-z0-9][a-z0-9-]{0,29}$ && "$name" != owner && "$name" != worker ]] || {
      echo "이름은 영문 소문자, 숫자, 하이픈으로 30자까지 쓴다. owner 와 worker 는 쓸 수 없다."; exit 1; } ;;
  *) sed -n '4,6p' "$0"; exit 1 ;;
esac

current="$(gcloud secrets versions access latest --secret="$SECRET")"
if [[ "$action" == list ]]; then
  python3 -c 'import json,sys; print("\n".join(json.load(sys.stdin)) or "(없음)")' <<< "$current"
  exit
fi

# 키는 명령 인자로 넘기지 않는다. 표준 입력과 권한 600 파일로만 오간다.
umask 077
mkdir -p "$KEY_DIR"
file="$KEY_DIR/$name.key"
# 중간에 끊긴 뒤 다시 돌려도 되게, 이미 있거나 이미 없는 이름이면 목록은 두고 아래의 서버 반영만 다시 한다.
changed="$(python3 -c '
import json, pathlib, secrets, sys
action, name, file = sys.argv[1], sys.argv[2], pathlib.Path(sys.argv[3])
keys = json.load(sys.stdin)
before = dict(keys)
if action == "add":
    keys.setdefault(name, secrets.token_hex(24))
    file.write_text(keys[name])
elif name in keys:
    file.write_text(keys.pop(name))  # 막혔는지 확인할 때 쓰고 끝나면 지운다
if keys != before:
    print(json.dumps(keys))
' "$action" "$name" "$file" <<< "$current")"
if [[ -n "$changed" ]]; then
  printf '%s' "$changed" | gcloud secrets versions add "$SECRET" --data-file=- >/dev/null
else
  echo "목록에 이미 반영돼 있다. 서버에만 다시 반영한다."
fi

# 버전 번호를 적어야 설정이 달라져 새 키 목록을 읽은 서버로 바뀐다.
version="$(gcloud secrets versions describe latest --secret="$SECRET" --format='value(name)')"
gcloud run services update "$SERVICE" --region="$REGION" --quiet \
  --update-secrets="CLIENT_KEYS=$SECRET:${version##*/}" >/dev/null

if [[ ! -f "$file" ]]; then
  echo "$name 은 목록에 없다. 이 Mac 에 키 파일도 없어 막혔는지는 확인하지 못했다."; exit
fi
base="$(gcloud run services describe "$SERVICE" --region="$REGION" --format='value(status.url)')"
# 요청한 적 없는 상품이라 키가 통하면 404, 막히면 401 이 온다.
want=404; [[ "$action" == remove ]] && want=401
code="$({ printf 'X-API-Key: '; cat "$file"; } | curl -sS -o /dev/null -w '%{http_code}' -H @- "$base/v1/links/0")" || true
[[ "$code" == "$want" ]] || { echo "$name: $code 가 왔다. $want 여야 한다. 같은 명령을 다시 돌린다."; exit 1; }

if [[ "$action" == add ]]; then
  echo "발급했다: $name   클립보드로 복사하려면  pbcopy < $file"
else
  rm "$file"
  echo "차단했다: $name"
fi
