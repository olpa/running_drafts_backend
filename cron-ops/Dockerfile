# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.13.0 AS uv

FROM python:3.15.0-slim AS builder
COPY --from=uv /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
WORKDIR /app
COPY app/pyproject.toml app/uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project
COPY app/src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

FROM golang:1.24-bookworm AS cron-builder
RUN CGO_ENABLED=0 GOBIN=/out go install github.com/aptible/supercronic@v0.2.33

FROM python:3.15.0-slim
RUN groupadd --gid 1000 running-drafts \
    && useradd --uid 1000 --gid running-drafts --no-create-home \
        --home-dir /app --shell /usr/sbin/nologin running-drafts \
    && mkdir /data \
    && chown running-drafts:running-drafts /data
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY --from=cron-builder /out/supercronic /usr/local/bin/supercronic
COPY cron-ops/crontab /app/crontab
COPY cron-ops/tasks /app/tasks
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    CRON_OPS_TASKS_DIR=/app/tasks
USER running-drafts
ENTRYPOINT ["supercronic"]
CMD ["/app/crontab"]
