# Contributing to Tessuvra ERP

Thank you for your interest in contributing to Tessuvra ERP!

## Project Overview

Tessuvra is a multi-tenant ERP built by **Omilique IT** with a single business codebase for both hosted SaaS and dedicated/standalone installations:

- **Backend:** Django + Django REST Framework (`apps/api`)
- **Frontend:** React Router + Vite + TypeScript (`apps/web`)
- **Database:** PostgreSQL (with Row-Level Security policies and PL/pgSQL ledger/stock guards)
- **API Contracts:** OpenAPI schemas in `contracts/` synced to generated TypeScript types in `apps/web/app/lib/generated/`

## Architecture & Engineering Invariants

Before making changes, review [AGENTS.md](AGENTS.md) and the relevant domain specification in `docs/`. Key rules include:

1. **Tenant & company scope are mandatory:** Business mutations must stay in backend services shared by the API and Django admin, preserve `tenant_scope` and company locks, and never rely on client-trusted role flags or fallback IDs.
2. **PostgreSQL safeguards:** New tenant-owned models require matching RLS policies, database triggers/guards where applicable, and restricted-role tests.
3. **Contract parity:** Changes to API endpoints or serializers must regenerate the affected contract in `contracts/` (`manage.py export_<domain>_contract`) and the TypeScript client types in `apps/web` (`npm run contract:generate`).
4. **No fake modules:** Unimplemented ERP modules must remain unavailable rather than stubbed UI placeholders.

## Local Development Setup

Requirements: Python 3.12+, `uv`, Node 22+, and PostgreSQL 18 (or SQLite for rapid local iteration).

```bash
# Backend (SQLite convenience)
cd apps/api
uv sync --frozen
export DJANGO_DEBUG=1 ERP_ALLOW_SQLITE=1 ERP_DEPLOYMENT_MODE=saas
uv run python manage.py migrate
export DEMO_PASSWORD="your-local-development-password"
uv run python manage.py seed_demo
uv run python manage.py runserver 127.0.0.1:8000
```

```bash
# Frontend (second terminal)
cd apps/web
npm ci
npm run dev
```

Open `http://127.0.0.1:5173` and sign in with `owner@example.test` and your `DEMO_PASSWORD`.

## Verification Before Opening a PR

Run the full local verification script against a disposable PostgreSQL database whenever possible:

```bash
TESSUVRA_TEST_DATABASE_URL=postgresql://localhost/tessuvra_test bash scripts/check-local.sh
```

Individual checks:

- **Backend:** `uv run ruff check .`, `uv run ruff format --check .`, `uv run python manage.py check`, `uv run python manage.py makemigrations --check --dry-run`, contract `--check` commands, and `uv run pytest -q`
- **Frontend:** `npm run contract:check`, `npm run format:check`, `npm run typecheck`, `npm run build`, and `ERP_TEST_BUILD=1 npm run test:e2e`

Note: SQLite skips PostgreSQL-specific RLS/concurrency tests and cannot validate high-precision numeric decimals in financial statements. Record any checks your local environment could not run in your pull request description.

## Pull Request Process

1. Fork the repository and create a branch from `main`.
2. Keep commits focused, include tests for new behavior or bug fixes, and update docs/contracts where applicable.
3. While hosted CI is paused, include `[skip ci]` in commit messages and paste your local check results in the PR summary.
4. Do not commit `.env*` files, SQLite databases, secrets, or Playwright traces.

## License

By contributing, you agree that your contributions will be licensed under the [Apache License 2.0](LICENSE).
