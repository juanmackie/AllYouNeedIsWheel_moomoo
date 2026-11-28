FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    WHEEL_DB_PATH=/data/options.db \
    WHEEL_LOG_DIR=/data/logs \
    EXECUTION_LEDGER_PATH=/data/execution_ledger.db \
    EXECUTION_HEARTBEAT_PATH=/data/execution_ledger.db.heartbeat.json

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

ENV PATH="/app/.venv/bin:${PATH}"

COPY app.py config.py run_api.py run_execution.py ./
COPY api ./api
COPY core ./core
COPY db ./db
COPY execution ./execution
COPY frontend ./frontend

RUN mkdir -p /data /data/logs

EXPOSE 8000 8001

CMD ["python", "run_api.py"]
