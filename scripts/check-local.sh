#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
export DJANGO_DEBUG=1 ERP_ALLOW_SQLITE=1
# The browser suite migrates and seeds this database. Ignore application DATABASE_URL.
export DATABASE_URL="${TESSUVRA_TEST_DATABASE_URL:-}"

if [[ -z "$DATABASE_URL" ]]; then
  printf '%s\n' 'Using development SQLite. PostgreSQL-specific checks will skip.'
fi

(
  cd "$root/apps/api"
  uv sync --frozen
  uv run ruff check .
  uv run ruff format --check .
  uv run python manage.py check
  uv run python manage.py makemigrations --check --dry-run
  uv run python manage.py spectacular --validate --fail-on-warn >/dev/null
  for contract in master purchasing accounting foundation sales; do
    uv run python manage.py "export_${contract}_contract" --check
  done
  dependencies=$(uv run python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
  uv run pip-audit --path "$dependencies"
  uv run pytest -q
)

(
  cd "$root/apps/web"
  npm ci
  npm run contract:check
  npm run audit:dependencies
  npm run format:check
  npm run typecheck
  npm run build
  ERP_TEST_BUILD=1 npm run test:e2e
)

python3 "$root/scripts/check_edge.py"
