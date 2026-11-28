# Gateway backend

FastAPI service implementing multi-provider LLM routing, circuit breakers, bounded retries, ordered failover, cost accounting, deferred delivery, and operator observability.

See the repository [README](../README.md) for architecture, configuration, and deployment. API details are in [docs/api.md](../docs/api.md).

## Common commands

```bash
python -m venv .venv
pip install -e ".[dev]"
alembic upgrade head
uvicorn app.main:app --reload --port 8000
pytest -q
ruff check app tests
ruff format --check app tests
mypy app
```

Tests require a Redis instance for shared gateway state (the suite uses DB 15 and a fresh SQLite database per test). Start one with:

```bash
docker run --rm -d --name shg-test-redis -p 6379:6379 redis:7-alpine
```

The application serves the compiled React dashboard from `app/static` at `/dashboard/`. Build it from `../frontend` with `npm run build`.
