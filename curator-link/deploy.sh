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
ISSUER="$NAME-issuer"
# 알림을 보내는 텔레그램 봇. 처음 한 번 이 Mac 의 설정에서 읽어 시크릿에 넣는다.
TELEGRAM_ENV="$HOME/.claude/channels/telegram/.env"
# 알림을 받는 대화방 번호는 공개 저장소에 적지 않는다. CONFIG 의 TELEGRAM_CHAT_ID 줄에 둔다.
TELEGRAM_CHAT_ID="$(sed -n 's/^TELEGRAM_CHAT_ID=//p' "$CONFIG" 2>/dev/null || true)"

gcloud auth list --filter=status:ACTIVE --format='value(account)' | grep -q . || {
  echo "gcloud 로그인이 안 돼 있다.  gcloud auth login"; exit 1; }
[[ -n "$PROJECT" && "$PROJECT" != "(unset)" ]] || {
  echo "GCP 프로젝트가 없다.  gcloud config set project <프로젝트ID>"; exit 1; }

[[ -n "$TELEGRAM_CHAT_ID" ]] || {
  echo "알림을 받을 대화방이 없다.  $CONFIG 에 TELEGRAM_CHAT_ID=<번호> 를 적는다"; exit 1; }

export CLOUDSDK_CORE_PROJECT="$PROJECT"
SA="$NAME@$PROJECT.iam.gserviceaccount.com"
ISSUER_SA="$ISSUER@$PROJECT.iam.gserviceaccount.com"
SQL_CONN="$PROJECT:$REGION:$SQL_INSTANCE"
say() { printf '\n\033[1m%s\033[0m\n' "$*"; }

gcloud services enable run.googleapis.com secretmanager.googleapis.com cloudscheduler.googleapis.com

say "1/5  전용 서비스 계정"
gcloud iam service-accounts describe "$SA" >/dev/null 2>&1 ||
  gcloud iam service-accounts create "$NAME" --display-name="제휴 링크 API"
gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$SA" \
  --role=roles/cloudsql.client --condition=None --format=none

gcloud iam service-accounts describe "$ISSUER_SA" >/dev/null 2>&1 ||
  gcloud iam service-accounts create "$ISSUER" --display-name="제휴 링크 발급기"

say "2/5  전용 DB 와 시크릿"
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

if ! have_secret "$NAME-telegram-token"; then
  token="$(grep -o 'TELEGRAM_BOT_TOKEN=.*' "$TELEGRAM_ENV" | cut -d= -f2- | tr -d "\"' \n")"
  [[ -n "$token" ]] || { echo "텔레그램 봇 토큰이 없다.  $TELEGRAM_ENV"; exit 1; }
  printf '%s' "$token" | put_secret "$NAME-telegram-token"
  unset token
fi
# 29CM 로그인. 값은 mac/login.sh 가 올리고, 발급기가 갱신된 것으로 바꿔 저장한다.
have_secret "$NAME-session" || gcloud secrets create "$NAME-session" --replication-policy=automatic >/dev/null
for secret in worker-key telegram-token session; do
  gcloud secrets add-iam-policy-binding "$NAME-$secret" --member="serviceAccount:$ISSUER_SA" \
    --role=roles/secretmanager.secretAccessor --format=none >/dev/null
done
gcloud secrets add-iam-policy-binding "$NAME-session" --member="serviceAccount:$ISSUER_SA" \
  --role=roles/secretmanager.secretVersionManager --format=none >/dev/null
# 로그인 없이 발급기를 켜면 들어온 요청을 모두 실패로 닫는다. 로그인을 올린 다음에 이어 간다.
[[ -n "$(gcloud secrets versions list "$NAME-session" --filter=state:enabled --format='value(name)')" ]] || {
  echo "29CM 로그인이 아직 없다.  mac/install.sh 와 login.sh 를 실행한 뒤 다시 돌린다."; exit 1; }

say "3/5  발급기 (밖에서 부를 수 없다)"
# 크롬 하나로 한 건씩 발급한다. 로그인 정보도 한 곳에서만 갱신되어야 하므로 인스턴스를 하나로 묶는다.
# 발급기는 요청을 차례로 처리한다. 동시 요청을 1로 두면 발급 중에 온 알림 호출이 거절되므로 줄을 서게 한다.
API_URL="https://$NAME-$(gcloud projects describe "$PROJECT" --format='value(projectNumber)').$REGION.run.app"
ISSUER_URL="${API_URL/$NAME/$ISSUER}"
gcloud run deploy "$ISSUER" --source=issuer --region="$REGION" --quiet \
  --service-account="$ISSUER_SA" --no-allow-unauthenticated \
  --max-instances=1 --concurrency=4 --cpu=1 --memory=2Gi --timeout=180 --execution-environment=gen2 \
  --set-env-vars="API_BASE=$API_URL,TELEGRAM_CHAT_ID=$TELEGRAM_CHAT_ID,SESSION_SECRET=projects/$PROJECT/secrets/$NAME-session" \
  --set-secrets="WORKER_KEY=$NAME-worker-key:latest,TELEGRAM_BOT_TOKEN=$NAME-telegram-token:latest"
for caller in "$SA" "$ISSUER_SA"; do
  gcloud run services add-iam-policy-binding "$ISSUER" --region="$REGION" \
    --member="serviceAccount:$caller" --role=roles/run.invoker --format=none >/dev/null
done
# 발급 결과 알림을 20분마다 모아 보낸다. 보낼 것이 없으면 아무 일도 하지 않는다.
verb=create
gcloud scheduler jobs describe "$ISSUER-notify" --location="$REGION" >/dev/null 2>&1 && verb=update
gcloud scheduler jobs "$verb" http "$ISSUER-notify" --location="$REGION" --schedule="*/20 * * * *" \
  --uri="$ISSUER_URL/notify" --http-method=POST --attempt-deadline=180s --max-retry-attempts=2 \
  --oidc-service-account-email="$ISSUER_SA" --oidc-token-audience="$ISSUER_URL" --format=none

say "4/5  API 서버"
# 인스턴스를 하나로 묶는다. 포켓과 같은 작은 DB 를 쓰므로 연결이 늘어나지 않게 한다.
gcloud run deploy "$NAME" --source=server --region="$REGION" --quiet \
  --service-account="$SA" --allow-unauthenticated \
  --max-instances=1 --concurrency=80 --memory=512Mi --timeout=60 \
  --set-cloudsql-instances="$SQL_CONN" \
  --update-env-vars="ISSUER_URL=$ISSUER_URL" \
  --set-secrets="DATABASE_URL=$NAME-database-url:latest,API_KEY=$NAME-api-key:latest,CLIENT_KEYS=$NAME-client-keys:latest,WORKER_KEY=$NAME-worker-key:latest"

say "5/5  연기 검사와 이 Mac 의 설정"
BASE="$(gcloud run services describe "$NAME" --region="$REGION" --format='value(status.url)')"
curl -fsS "$BASE/health"; echo
code="$(curl -sS -o /dev/null -w '%{http_code}' -d '' "$BASE/worker/claim")"
[[ "$code" == "401" ]] || { echo "키 없이 $code 가 왔다. 401 이어야 한다."; exit 1; }

api_key="$(gcloud secrets versions access latest --secret="$NAME-api-key")"
worker_key="$(gcloud secrets versions access latest --secret="$NAME-worker-key")"
# 요청한 적 없는 상품이라 404 가 정상이다. 키가 통하고 DB 까지 닿는다는 뜻이다.
code="$(printf 'X-API-Key: %s' "$api_key" | curl -sS -o /dev/null -w '%{http_code}' -H @- "$BASE/v1/links/0")"
[[ "$code" == "404" ]] || { echo "키를 넣었는데 $code 가 왔다. 404 여야 한다."; exit 1; }

mkdir -p "$(dirname "$CONFIG")"
umask 077
# 사람이 적어 둔 다른 줄은 그대로 둔다.
others="$(grep -vE '^(API_BASE|API_KEY|WORKER_KEY)=' "$CONFIG" || true)"
printf 'API_BASE=%s\nAPI_KEY=%s\nWORKER_KEY=%s\n%s\n' \
  "$BASE" "$api_key" "$worker_key" "$others" > "$CONFIG"
chmod 600 "$CONFIG"
echo "주소 $BASE   키는 $CONFIG 에 있다."
