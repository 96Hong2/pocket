FROM python:3.13-slim AS deps
COPY --from=ghcr.io/astral-sh/uv:0.13.8 /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1
WORKDIR /srv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.13-slim
RUN useradd --create-home --uid 10001 curator
WORKDIR /srv
COPY --from=deps /srv/.venv /srv/.venv
COPY app /srv/app
ENV PATH="/srv/.venv/bin:${PATH}" PYTHONUNBUFFERED=1 PORT=8080
USER curator
CMD ["sh", "-c", "exec uvicorn app.asgi:app --host 0.0.0.0 --port ${PORT} --no-access-log --no-server-header"]
