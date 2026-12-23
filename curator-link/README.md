# 29CM 제휴 링크 API

29CM 상품 주소를 보내면 큐레이터 계정의 제휴 링크를 돌려준다. 포켓 앱과 코드, 계정, DB 를 나누어 쓴다.

```bash
source ~/.config/pocket/curator-link.env
curl -X POST "$API_BASE/v1/links" \
  -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"url": "https://www.29cm.co.kr/products/1234567"}'
# {"productId":1234567,"status":"done","link":"https://curator.29cm.co.kr/short-link/goods/…","productName":"…"}
```

| 응답 | 뜻 |
| --- | --- |
| 200 | 발급됨. `link` 를 쓴다 |
| 202 | 25초 안에 못 끝냄. `GET /v1/links/{productId}` 로 다시 조회한다 |
| 401 / 422 | API 키가 틀림 / 29CM 상품 주소가 아님 |
| 413 | 요청 본문이 8KB 를 넘음 |
| 429 | 키 하나로 1분에 30번 넘게 부름 |
| 404 | 29CM 에 없거나 판매가 끝난 상품 |
| 502 / 503 | 발급 실패 / 29CM 로그인이 풀림. 다시 요청하면 새로 시도한다 |

## 구조

```
호출하는 쪽 ─HTTPS→ Cloud Run curator-link ─ Cloud SQL (대기열과 발급된 링크)
                          ↑ 5초마다 확인(발급 뒤 1분은 0.5초마다)
              Mac 의 작업자(launchd) → 전용 크롬(29CM 로그인) → 결과 저장 → 텔레그램 알림(20분마다 묶음)
```

**서버가 직접 발급하지 않는 까닭**: 29CM 은 브라우저가 아닌 접속을 403 으로 막는다. 그 차단을 속여 넘기지 않고,
큐레이터 본인이 로그인해 둔 크롬 안에서, 상품 페이지의 「공유」 버튼이 부르는 API 를 불러 발급한다(`issue_direct.js`).
로그인 만료처럼 답이 분명하지 않으면 상품 페이지를 열어 그 버튼을 누른다(`issue_link.js`).
이어지는 요청은 2.1초에 한 건씩 처리한다(`ISSUE_INTERVAL_SECONDS`).
크롬은 요청이 있을 때 화면 없이 뜨고, 요청이 15초 동안 없으면 닫힌다. 사람이 쓰는 크롬과 폴더(`~/.local/share/curator-link/chrome`)가 다르다.
그래서 **Mac 이 꺼져 있거나 잠들면 요청은 202 로 쌓이고, 다시 켜지면 이어서 발급된다.**
발급 결과 알림은 처음 쌓인 뒤 20분 동안 모아 한 메시지로 보낸다. 모아 둔 것은 `~/.local/state/curator-link/notices.json` 에 있다.
29CM 로그인이 풀린 것은 사람이 손써야 하므로 바로 알린다.

**29CM 큐레이터 약관 때문에 지키는 것**
- 이용 권한을 남에게 나누어 주면 안 된다(제10조 2항). API 키는 본인만 쓴다.
- 자동 접속으로 생긴 클릭은 무효 클릭이다(운영정책). 발급한 링크를 프로그램으로 열어 확인하지 않는다.

## 배포와 운영

```bash
./curator-link/deploy.sh           # 서버. 처음이면 gcloud auth login 먼저
./curator-link/worker/install.sh   # 발급 작업자. 구글 크롬이 있는 Mac 에서
~/.local/share/curator-link/login.sh   # 처음 한 번과 29CM 로그인이 풀렸을 때. 열리는 창에서 본인이 로그인한다
tail -f ~/.local/state/curator-link/worker.log

# 하루 발급 한도는 기본으로 없다. 걸려면 DAILY_LIMIT 에 24시간 건수를 넣는다
gcloud run services update curator-link --region asia-northeast3 --update-env-vars DAILY_LIMIT=500
# 걸어 둔 한도를 정한 시각까지 푼다. 그 시각까지 발급한 건은 한도에 세지 않고, 지나면 저절로 돌아온다
gcloud run services update curator-link --region asia-northeast3 \
  --update-env-vars DAILY_LIMIT_OFF_UNTIL=2026-12-23T00:00:00+09:00
```

## 키와 요청 기록

쓰는 곳마다 키를 따로 발급하면 요청 기록에 이름이 남고, 한 곳만 골라 차단할 수 있다.

```bash
./curator-link/keys.sh add blog      # 키는 화면에 나오지 않고 ~/.config/pocket/curator-link-keys/blog.key 에 저장된다
./curator-link/keys.sh remove blog
```

서버는 `/health` 말고 모든 경로에서 키를 먼저 확인하고, 8KB 가 넘는 본문은 받지 않는다.
요청마다 키 이름, 막은 이유, 상품번호, 접속 주소를 남긴다. 키와 본문은 남기지 않는다. 기록은 30일 보관된다.

```bash
# 최근 하루의 요청. 막은 것만 보려면 조건에  AND jsonPayload.blocked:*  를 더한다
gcloud logging read 'resource.labels.service_name="curator-link" AND jsonPayload.event="request"' \
  --freshness=1d --format='value(timestamp,jsonPayload.message,jsonPayload.productId,jsonPayload.ip)'
```

테스트는 실제 PostgreSQL 이 필요하다: `cd curator-link/server && TEST_DATABASE_URL=… uv run pytest`
