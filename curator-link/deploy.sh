#!/usr/bin/env bash
# 제휴 링크 API 를 포켓과 같은 GCP 프로젝트에 별도 서비스로 올린다. 몇 번을 다시 돌려도 된다.
#
#   gcloud auth login   # 처음 한 번. 브라우저에서 본인이 한다
#   ./curator-link/deploy.sh
#
# 포켓과 나누어 두는 것: Cloud Run 서비스, 서비스 계정, DB 와 DB 계정, 시크릿.
# 함께 쓰는 것: GCP 프로젝트와 Cloud SQL 인스턴스(pocket-sql).
set -euo pipefail
cd "$(dirname "$0")"

PROJECT="${POCKET_GCP_PROJECT:-$(gcloud config get-value project 2>/dev/null)}"
REGION="${POCKET_GCP_REGION:-asia-northeast3}"
SQL_INSTANCE="${POCKET_SQL_INSTANCE:-pocket-sql}"
NAME=curator-link
DB=curator_link
CONFIG="$HOME/.config/pocket/curator-link.env"

gcloud auth list --filter=status:ACTIVE --format='value(account)' | grep -q . || {
  echo "gcloud 로그인이 안 돼 있다.  gcloud auth login"; exit 1; }
[[ -n "$PROJECT" && "$PROJECT" != "(unset)" ]] || {
  echo "GCP 프로젝트가 없다.  gcloud config set project <프로젝트ID>"; exit 1; }

export CLOUDSDK_CORE_PROJECT="$PROJECT"
SA="$NAME@$PROJECT.iam.gserviceaccount.com"
SQL_CONN="$PROJECT:$REGION:$SQL_INSTANCE"
say() { printf '\n\033[1m%s\033[0m\n' "$*"; }

say "1/4  전용 서비스 계정"
gcloud iam service-accounts describe "$SA" >/dev/null 2>&1 ||
  gcloud iam service-accounts create "$NAME" --display-name="제휴 링크 API"
gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$SA" \
  --role=roles/cloudsql.client --condition=None --format=none

say "2/4  전용 DB 와 시크릿"
have_secret() { gcloud secrets describe "$1" >/dev/null 2>&1; }
put_secret() { gcloud secrets create "$1" --replication-policy=automatic --data-file=- >/dev/null; }

gcloud sql databases describe "$DB" --instance="$SQL_INSTANCE" >/dev/null 2>&1 ||
  gcloud sql databases create "$DB" --instance="$SQL_INSTANCE"
if ! have_secret "$NAME-database-url"; then
  password="$(openssl rand -hex 24)"
  # 지난번에 계정만 만들고 끊겼으면 새 비밀번호로 바꿔 이어 간다.
  if gcloud sql users list --instance="$SQL_INSTANCE" --format='value(name)' | grep -qx "$DB"; then
    gcloud sql users set-password "$DB" --instance="$SQL_INSTANCE" --password="$password" >/dev/null
  else
    gcloud sql users create "$DB" --instance="$SQL_INSTANCE" --password="$password" >/dev/null
  fi
  printf 'postgresql://%s:%s@/%s?host=/cloudsql/%s' "$DB" "$password" "$DB" "$SQL_CONN" |
    put_secret "$NAME-database-url"
  unset password
fi
for key in api-key worker-key; do
  have_secret "$NAME-$key" || openssl rand -hex 24 | tr -d '\n' | put_secret "$NAME-$key"
done
# 쓰는 곳마다 따로 준 키의 목록. keys.sh 가 고친다.
have_secret "$NAME-client-keys" || printf '{}' | put_secret "$NAME-client-keys"
# 시크릿마다 따로 허용한다. 이 서비스 계정은 포켓의 시크릿을 읽지 못한다.
for secret in database-url api-key client-keys worker-key; do
  gcloud secrets add-iam-policy-binding "$NAME-$secret" --member="serviceAccount:$SA" \
    --role=roles/secretmanager.secretAccessor --format=none >/dev/null
done

say "3/4  서비스"
# 인스턴스를 하나로 묶는다. 포켓과 같은 작은 DB 를 쓰므로 연결이 늘어나지 않게 한다.
gcloud run deploy "$NAME" --source=server --region="$REGION" --quiet \
  --service-account="$SA" --allow-unauthenticated \
  --max-instances=1 --concurrency=80 --memory=512Mi --timeout=60 \
  --set-cloudsql-instances="$SQL_CONN" \
  --set-secrets="DATABASE_URL=$NAME-database-url:latest,API_KEY=$NAME-api-key:latest,CLIENT_KEYS=$NAME-client-keys:latest,WORKER_KEY=$NAME-worker-key:latest"

say "4/4  연기 검사와 이 Mac 의 설정"
BASE="$(gcloud run services describe "$NAME" --region="$REGION" --format='value(status.url)')"
curl -fsS "$BASE/health"; echo
code="$(curl -sS -o /dev/null -w '%{http_code}' -d '' "$BASE/worker/claim")"
[[ "$code" == "401" ]] || { echo "키 없이 $code 가 왔다. 401 이어야 한다."; exit 1; }

api_key="$(gcloud secrets versions access latest --secret="$NAME-api-key")"
worker_key="$(gcloud secrets versions access latest --secret="$NAME-worker-key")"
# 요청한 적 없는 상품이라 404 가 정상이다. 키가 통하고 DB 까지 닿는다는 뜻이다.
code="$(curl -sS -o /dev/null -w '%{http_code}' -H "X-API-Key: $api_key" "$BASE/v1/links/0")"
[[ "$code" == "404" ]] || { echo "키를 넣었는데 $code 가 왔다. 404 여야 한다."; exit 1; }

mkdir -p "$(dirname "$CONFIG")"
umask 077
printf 'API_BASE=%s\nAPI_KEY=%s\nWORKER_KEY=%s\nNOTIFY_COMMAND=~/.claude/scripts/tg_send.sh\n' \
  "$BASE" "$api_key" "$worker_key" > "$CONFIG"
chmod 600 "$CONFIG"
echo "주소 $BASE   키는 $CONFIG 에 있다. 이어서 worker/install.sh 를 돌린다."
