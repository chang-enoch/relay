# Relay backend: FastAPI under uvicorn. The same image runs locally (docker compose) and on ECS.
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.12.3 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project

COPY src ./src

RUN useradd --system --uid 10001 relay
USER relay

EXPOSE 8000
# Client addresses come from X-Forwarded-For via RELAY_TRUSTED_PROXY_HOPS (see config.py),
# not uvicorn's --proxy-headers, which would trust whatever the client put there.
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
