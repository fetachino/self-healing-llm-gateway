# Contributing

Thanks for improving Self-Healing LLM Gateway. Keep changes focused, tested, and consistent with the existing operational contracts.

## Development setup

```bash
# Backend
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -e ".[dev]"
alembic upgrade head

# Frontend
cd ../frontend
npm ci
npm run dev
```

PostgreSQL and Redis can be provided by `docker compose up -d postgres redis`. The test suite uses a fresh SQLite database per test and needs Redis for shared gateway state (DB 15); it does not need PostgreSQL.

## Quality gates

Run all of these before opening a pull request:

```bash
cd backend
pytest -q
ruff check app tests
ruff format --check app tests
mypy app

cd ../frontend
npm run build

cd ..
docker compose config --quiet
```

Changes to routing, breaker behavior, cost accounting, or queue semantics need tests that exercise the failure path, not only the happy path. Add an Alembic migration for schema changes; do not edit an already-applied migration. Regenerate the client build if the frontend changes.

## Pull requests

- Keep each pull request scoped to one behavior or documentation change.
- Describe the failure mode being changed and the verification performed.
- Include tests and update documentation when the public API or configuration changes.
- Do not commit `.env`, credentials, database files, generated screenshots from fabricated data, or build output.
- Do not force-push shared branches or rewrite release history.

## Commit style

Use an imperative subject line, optionally with a conventional prefix:

```text
feat: add half-open probe cap
fix: preserve cost provenance on cache hits
docs: document deferred polling semantics
```

## License

By contributing, you agree that your contribution is licensed under the Apache License 2.0.
