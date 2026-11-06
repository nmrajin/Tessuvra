#!/usr/bin/env bash
set -euo pipefail
# Called from apps/api by Playwright. Seed data is opt-in and development-only.
export DJANGO_SETTINGS_MODULE=erp.browser_test_settings
uv run python manage.py migrate --noinput
uv run python manage.py seed_demo
exec uv run python manage.py runserver 127.0.0.1:8000 --noreload
