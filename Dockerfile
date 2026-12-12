FROM python:3.12-slim AS dependencies
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:0.9.5 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --link-mode=copy

FROM python:3.12-slim
ARG APP_VERSION=1.0.0
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 FOF_VERSION=$APP_VERSION
# Uploaded files live on the mounted volume; the root filesystem is read-only in the cluster.
ENV FOF_UPLOAD_DIR=/data/photos
WORKDIR /app
RUN useradd --uid 10001 --create-home app && mkdir -p /data/photos && chown app:app /data/photos
COPY --from=dependencies /app/.venv /app/.venv
COPY app ./app
COPY alembic.ini ./
COPY migrations ./migrations
USER 10001
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
