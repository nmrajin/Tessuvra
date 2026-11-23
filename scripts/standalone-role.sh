#!/usr/bin/env bash
set -euo pipefail

: "${TESSUVRA_RUNTIME_USER:?Set the standalone runtime role}"
: "${TESSUVRA_RUNTIME_PASSWORD:?Set the standalone runtime password}"
[[ "$TESSUVRA_RUNTIME_USER" =~ ^[a-z][a-z0-9_]{1,39}$ ]]
[[ "$TESSUVRA_RUNTIME_USER" != "$PGUSER" ]]

psql --no-psqlrc --no-password --quiet --set=ON_ERROR_STOP=1 <<'SQL'
\getenv runtime_user TESSUVRA_RUNTIME_USER
\getenv runtime_password TESSUVRA_RUNTIME_PASSWORD
\getenv database PGDATABASE

SELECT format(
    'CREATE ROLE %I LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT PASSWORD %L',
    :'runtime_user', :'runtime_password'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'runtime_user')
\gexec

-- Check existing roles before granting access. Existing passwords are managed by the operator.
SELECT (
  SELECT NOT (rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole OR rolreplication)
  AND rolcanlogin
  FROM pg_roles WHERE rolname = :'runtime_user'
) AND NOT EXISTS (
  SELECT 1 FROM pg_roles privileged
  WHERE privileged.rolname <> :'runtime_user'
    AND pg_has_role(:'runtime_user'::name, privileged.oid, 'MEMBER')
) AS acceptable
\gset
\if :acceptable
\else
  \echo The runtime role is privileged or has other role memberships.
  SELECT 1 / 0;
\endif

GRANT CONNECT ON DATABASE :"database" TO :"runtime_user";
GRANT USAGE ON SCHEMA public TO :"runtime_user";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO :"runtime_user";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO :"runtime_user";
REVOKE INSERT, UPDATE, DELETE ON TABLE django_migrations FROM :"runtime_user";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"runtime_user";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO :"runtime_user";
SQL
