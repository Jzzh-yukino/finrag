# Repository Guidelines

## Project Structure & Module Organization

- `app/api/`: FastAPI HTTP/SSE endpoints; `app/main.py`: server entry point.
- `app/rag/`: ingestion, chunking, retrieval, generation, and citation verification.
- `app/core/`, `app/infra/`: configuration, logging, caching, and observability.
- `app/eval/`: benchmarks and evaluation database handling.
- `frontend/src/`: components, views, composables, services, and shared `style.css`.
- `tests/`, `frontend/tests/`: backend and frontend tests.
- `deploy/postgres/init/`: database extensions; `scripts/`: load testing and observability checks.

## Build, Test, and Development Commands

Use Python 3.11+ (CI: 3.12), Node.js 22, and a virtual environment. Copy `.env.example` to `.env` if absent; set `EMBEDDING_MODE=mock` and `LLM_MODE=mock` for offline development.

From the repository root:

- `python -m pip install -e ".[dev]"`: install backend/development dependencies.
- `docker compose up -d`: start PostgreSQL/pgvector on port 5433; Redis requires a separate service.
- `python -m app.rag --companies 5 --years 2025`: initialize storage and ingest sample reports.
- `python -m app.main`: start the API on port 8001.
- `ruff check app tests scripts`: run backend lint checks.
- `python -m pytest tests/ -q`: run backend tests.
- `python -m app.eval.runner`: benchmark using the evaluation database.

From `frontend/`, run `npm ci` to install locked dependencies, `npm run dev` for port 5174, `npm test` for Vitest, and `npm run build` for TypeScript checking and production output.

## Coding Style & Naming Conventions

Use four-space Python indentation, type hints, `snake_case` functions/modules, and `PascalCase` classes. Ruff targets Python 3.11 with a 100-character line setting. Follow existing TypeScript style: two spaces, single quotes, and omitted semicolons. Use `PascalCase.vue` components and `useX.ts` composables. Keep frontend state logic in services; SSE answers replace complete snapshots.

## Testing Guidelines

Backend tests use pytest/pytest-asyncio and `test_*.py`; frontend tests use Vitest and `*.test.ts`, with jsdom for component tests. No numeric coverage threshold is configured. Add regression tests for behavior changes.

Full backend tests require PostgreSQL/pgvector and Redis (`REDIS_URL`). Point `PG_DSN` at disposable data: integration fixtures truncate tables. Benchmarks default to a separate `_eval` database; keep `EVAL_PG_DSN` isolated. Mock results validate pipeline behavior, not retrieval quality.

## Commit & Pull Request Guidelines

Follow history's `type(scope): summary` pattern, such as `fix(verify): handle full-width digits`; scopes are optional. PRs should explain behavior, link relevant issues, list checks and skipped tests, and include screenshots for visible UI changes.

## Security & Contributor Safety

Keep credentials in local environment configuration, never commits or logs. Preserve unrelated uncommitted work. Obtain explicit authorization before pushing, deploying, or modifying production data.
