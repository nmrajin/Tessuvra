# Tessuvra ERP — foundation

An independent Django/DRF backend and React Router/Vite staff workspace. This first slice proves company-scoped data and Django-admin-driven configuration. It does not contain purchasing, stock or ledger transactions yet.

Omilique IT is building one complete ERP for both hosted SaaS and standalone/dedicated installation, with the full previously scoped business modules. Both modes share the same business code, APIs, schema and migrations. Customer tenancy, commercial entitlements, deployment packaging and the remaining ERP modules are still implementation work. See [product and delivery direction](docs/SAAS_DIRECTION.md). The studio's portfolio repositories are separate from this product.

## Quick local development

Requirements: Python 3.12+, uv and Node 22+. Use two terminals from this directory.

Backend (explicit SQLite development convenience):

```bash
cd apps/api
uv sync --frozen
export DJANGO_DEBUG=1 ERP_ALLOW_SQLITE=1
uv run python manage.py migrate
# Supply your own local-only password, at least 12 characters:
export DEMO_PASSWORD='your-local-development-password'
uv run python manage.py seed_demo
uv run python manage.py runserver 127.0.0.1:8000
```

Frontend:

```bash
cd apps/web
npm ci
npm run dev
```

Open http://127.0.0.1:5173 and sign in with **owner@example.test** and the DEMO_PASSWORD supplied when the account was first created. The seed command never automatically resets an existing user's password. It creates two clearly marked demo companies only when explicitly invoked with development settings; it refuses production settings.

The frontend proxies API/admin/static requests to Django, keeping the browser on one origin. No browser access/refresh tokens or production seed fallbacks are used. Fonts are served locally.

## See company configuration work

1. Open Company settings, change the display name, terminology or accent and save a draft.
2. Check the preview. The published workspace remains unchanged.
3. Publish; the frontend reloads the backend configuration. Refresh the browser to verify persistence.
4. Switch to the second company and verify it is unchanged.
5. Alternatively open Django admin → Configuration revisions, add a revision using the current published base version, and use the Publish action. The frontend consumes that publication too.

Only work references are currently available as a module. Planned modules cannot be enabled until implemented. Company administrators cannot edit or delete published revisions or grant themselves global user/membership access.

## Checks

```bash
cd apps/api
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```

The test settings explicitly permit SQLite only when DATABASE_URL is absent. Set a PostgreSQL DATABASE_URL to run the two concurrency tests; SQLite skips them instead of pretending to verify row locking.

```bash
cd apps/web
npm run format:check
npm run typecheck
npm run build
npx playwright install chromium --only-shell
npm run test:e2e
```

Browser tests start the real API and frontend on ports 8000/5173 and use an isolated development SQLite file by default, or DATABASE_URL if supplied. They use dedicated example.test accounts. Do not point them at a production database. No production login credentials are bundled.

## PostgreSQL / Docker local integration

```bash
cp .env.example .env
# Set your local secrets; URL-encode special characters in DATABASE_URL credentials.
docker compose build
docker compose run --rm api uv run --no-dev python manage.py migrate
docker compose run --rm api uv run --no-dev python manage.py seed_demo
docker compose up
```

Open http://127.0.0.1:8080. Demo seeding is optional; for real local provisioning, use createsuperuser, add Company and Membership records, and publish an initial configuration. A platform superuser needs an explicit company membership to operate company-scoped configuration.

Compose is development integration only and was not executed in the initial workspace (no Docker daemon). Production needs TLS/reverse-proxy validation, secrets management, security review, MFA, distributed throttling, observability and proven backup/restore before deployment.

## API surface

| Endpoint | Access |
|---|---|
| GET /api/v1/session/ | Session status + CSRF cookie |
| POST /api/v1/auth/login/, logout/ | CSRF-protected session operations |
| GET /api/v1/companies/{id}/bootstrap/ | Active company members |
| GET/POST /api/v1/companies/{id}/configuration/ | Company administrators |
| POST /api/v1/companies/{id}/configuration/{revision}/publish/ | Company administrators; base-version conflict checks |
| GET/POST /api/v1/companies/{id}/work-references/ | Members read; administrators create when enabled |
| GET /api/v1/companies/{id}/activity/ | Company administrators |

## Repository workflow

This project is a standalone repository. Its root contains `apps/`, `infra/`, `scripts/` and the CI configuration. All commands above run from this repository root.

The private [GitHub](https://github.com/nmrajin/Tessuvra) and [GitLab](https://gitlab.com/nmrajin/Tessuvra) repositories hold the product source. Keep changes in the new repositories; the legacy DMA ERP repository is a requirements reference and has no runtime dependency on this application. Do not commit environment files, development databases or browser traces.

Both `.github/workflows/ci.yml` and `.gitlab-ci.yml` run backend checks with PostgreSQL, frontend checks/build, and browser tests against the real backend.

See [foundation status](docs/FOUNDATION_STATUS.md) and [agent conventions](AGENTS.md) for current limits and next steps.
