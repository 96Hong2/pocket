FROM python:3.13-slim
# 29CM 은 진짜 브라우저만 받는다. 배포판의 크로미움이 아니라 구글 크롬을 넣는다.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && curl -fsSL -o /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb \
 && apt-get install -y --no-install-recommends /tmp/chrome.deb \
 && rm -rf /tmp/chrome.deb /var/lib/apt/lists/*
RUN useradd --create-home --uid 10001 issuer
WORKDIR /srv
COPY *.py *.js ./
ENV PYTHONUNBUFFERED=1 PORT=8080
USER issuer
CMD ["python", "issuer.py"]
