#!/usr/bin/env bash
set -euo pipefail

scratch=$(mktemp -d)
project="tessuvra-standalone-ci-${BASHPID}-${RANDOM}"
compose=(docker compose --project-name "$project" --env-file "$scratch/env" -f compose.standalone.yaml)
cleanup() {
  if [[ -f "$scratch/env" ]]; then
    "${compose[@]}" down --volumes --remove-orphans
  fi
  rm -rf -- "$scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost   -addext 'subjectAltName=DNS:localhost' -keyout "$scratch/key.pem" -out "$scratch/cert.pem" >/dev/null 2>&1
cat > "$scratch/env" <<EOF
TESSUVRA_IMAGE_TAG=$project
TESSUVRA_HOST=localhost
TESSUVRA_BIND_ADDRESS=127.0.0.1
TESSUVRA_TLS_PORT=18443
TESSUVRA_TLS_CERTIFICATE=$scratch/cert.pem
TESSUVRA_TLS_PRIVATE_KEY=$scratch/key.pem
ERP_STANDALONE_TENANT_ID=9d08b4b2-9e41-4fd4-a12c-3ae0733f09ff
DJANGO_SECRET_KEY=isolated-ci-only-key-do-not-use-outside-of-standalone-smoke-test
ERP_MFA_ENCRYPTION_KEYS=$(openssl rand -base64 32 | tr '+/' '-_')
TESSUVRA_MIGRATION_PASSWORD=isolated-migration-ci
TESSUVRA_RUNTIME_PASSWORD=isolated-runtime-ci
TESSUVRA_MIGRATION_DATABASE_URL=postgresql://tessuvra_migrator:isolated-migration-ci@database:5432/tessuvra
TESSUVRA_RUNTIME_DATABASE_URL=postgresql://tessuvra_runtime:isolated-runtime-ci@database:5432/tessuvra
EOF

"${compose[@]}" config --quiet
if ! "${compose[@]}" up -d --build --wait --wait-timeout 120; then
  "${compose[@]}" ps
  "${compose[@]}" logs --tail 40 migrate runtime-grants api web
  exit 1
fi
curl --silent --show-error --fail --retry 5 --retry-all-errors --cacert "$scratch/cert.pem"   --resolve localhost:18443:127.0.0.1 https://localhost:18443/ready/ | grep -q 'ready'
curl --silent --show-error --fail --cacert "$scratch/cert.pem"   --resolve localhost:18443:127.0.0.1 -D "$scratch/headers" https://localhost:18443/login -o /dev/null
grep -qi '^Strict-Transport-Security:' "$scratch/headers"
"${compose[@]}" exec -T -e DJANGO_SUPERUSER_PASSWORD=isolated-standalone-owner-ci api   uv run --no-dev python manage.py createsuperuser --noinput --email owner@example.test
"${compose[@]}" exec -T api uv run --no-dev python manage.py bootstrap_standalone   --name 'Standalone CI' --slug standalone-ci --operator-email owner@example.test
"${compose[@]}" exec -T api uv run --no-dev python manage.py provision_company   --tenant 9d08b4b2-9e41-4fd4-a12c-3ae0733f09ff --name 'Test company' --slug test-company   --operator-email owner@example.test --admin-email owner@example.test
