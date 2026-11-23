#!/usr/bin/env bash
set -euo pipefail

usage() {
  printf '%s\n' 'Usage: bash scripts/postgres-recovery.sh backup ARCHIVE'     '       bash scripts/postgres-recovery.sh rehearse ARCHIVE'     'Set PGHOST, PGUSER, PGDATABASE and the libpq authentication settings for the operation.' >&2
  exit 2
}

[[ $# == 2 ]] || usage
[[ -n ${PGHOST:-} && -n ${PGUSER:-} && -n ${PGDATABASE:-} ]] || usage
action=$1
archive=$2

case "$action" in
  backup)
    umask 077
    [[ ! -e "$archive" ]] || { printf '%s\n' 'The archive path already exists.' >&2; exit 1; }
    temporary=$(mktemp -- "${archive}.tmp.XXXXXXXX")
    trap 'rm -f -- "$temporary"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    pg_dump --no-password --format=custom --file="$temporary"
    pg_restore --list -- "$temporary" >/dev/null
    # A same-directory hard link publishes the completed archive without replacing an existing file.
    ln -T -- "$temporary" "$archive"
    printf '%s\n' 'Database archive created.'
    ;;
  rehearse)
    [[ -f "$archive" && -r "$archive" ]] || { printf '%s\n' 'Archive is not readable.' >&2; exit 1; }
    # Rehearsals only restore into a database this invocation creates.
    # PGDATABASE names the maintenance database on an isolated restore server.
    [[ "$PGDATABASE" =~ ^[A-Za-z0-9_]+$ ]] || usage
    pg_restore --list -- "$archive" >/dev/null
    scratch_db="tessuvra_drill_${BASHPID}_${RANDOM}_${RANDOM}"
    createdb --no-password --maintenance-db="$PGDATABASE" --template=template0 -- "$scratch_db"
    cleanup() { dropdb --no-password --maintenance-db="$PGDATABASE" --if-exists -- "$scratch_db"; }
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    pg_restore --no-password --exit-on-error --single-transaction --no-owner --no-privileges       --dbname="$scratch_db" -- "$archive"
    psql --no-psqlrc --no-password --set=ON_ERROR_STOP=1 --dbname="$scratch_db" >/dev/null <<'SQL'
DO $check$
BEGIN
 IF NOT EXISTS (
   SELECT 1 FROM django_migrations
   WHERE app = 'foundation' AND name = '0006_workreference_work_scope_identity'
 ) OR NOT EXISTS (
   SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
   WHERE n.nspname = 'public' AND c.relname = 'foundation_company'
         AND c.relrowsecurity AND c.relforcerowsecurity
 ) OR NOT EXISTS (
   SELECT 1 FROM pg_trigger t
   WHERE t.tgrelid = 'public.accounting_journalentry'::regclass
         AND t.tgname = 'acct_entry_guard' AND t.tgenabled IN ('O', 'A')
 ) THEN
   RAISE EXCEPTION 'Restored database is missing required Tessuvra schema or guards';
 END IF;
END $check$;
SELECT count(*) FROM foundation_tenant;
SELECT count(*) FROM foundation_company;
SELECT count(*) FROM accounting_journalentry;
SQL
    cleanup
    trap - EXIT
    printf '%s\n' 'Restored and checked the archive in a temporary database.'
    ;;
  *)
    usage
    ;;
esac
