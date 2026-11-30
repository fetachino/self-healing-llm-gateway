# syntax=docker/dockerfile:1.7
# Build the dashboard, then bake it into the API image so one container serves both.
FROM node:22-alpine AS dashboard
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build -- --outDir /build/dist

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

COPY backend/pyproject.toml backend/README.md backend/alembic.ini ./
COPY backend/alembic ./alembic
COPY backend/app ./app
RUN pip install --no-cache-dir .
COPY --from=dashboard /build/dist ./app/static

RUN addgroup --system --gid 10001 gateway \
    && adduser --system --uid 10001 --ingroup gateway --home /app gateway \
    && chown -R gateway:gateway /app
USER gateway

EXPOSE 8000
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=15s --timeout=3s --start-period=25s --retries=5 \
  CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=2).status == 200 else 1)"
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --no-server-header --timeout-keep-alive 5 --timeout-graceful-shutdown 30 --limit-concurrency \"${SHG_WEB_LIMIT_CONCURRENCY:-1000}\" --backlog \"${SHG_WEB_BACKLOG:-2048}\" --workers \"${SHG_WEB_WORKERS:-1}\""]
