#!/usr/bin/env bash
# Database tasks for IIM (called by the root Makefile: make db-setup | db-reset | db-psql | db-prune).
# setup is idempotent: an existing database is kept and only migrations not applied yet are run.
# Reads database/.env (copy database/.env.example). Needs psql/createdb (Homebrew postgresql@17).
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
if [[ ! -f "$DIR/.env" ]]; then
  echo "No database/.env - run 'cp database/.env.example database/.env' and set PGPASSWORD." >&2
  exit 1
fi
set -a
# shellcheck disable=SC1091
source "$DIR/.env"
set +a
: "${IIM_DB:=iim}"
export PGHOST="${PGHOST:-localhost}" PGPORT="${PGPORT:-5432}" PGUSER PGPASSWORD

PSQL=(psql -X -v ON_ERROR_STOP=1 --quiet -d "$IIM_DB")

create() {
  if psql -X -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$IIM_DB'" | grep -q 1; then
    echo "Database $IIM_DB already exists."
  else
    createdb "$IIM_DB"
    echo "Created database $IIM_DB (owner $PGUSER)."
  fi
}

migrate() {
  "${PSQL[@]}" -c "CREATE TABLE IF NOT EXISTS schema_migrations (
                     version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
  local applied=0
  for file in "$DIR"/migrations/*.sql; do
    local version
    version="$(basename "$file" .sql)"
    if [[ -n "$("${PSQL[@]}" -tAc "SELECT 1 FROM schema_migrations WHERE version = '$version'")" ]]; then
      continue
    fi
    echo "Applying $version"
    "${PSQL[@]}" --single-transaction -f "$file" \
      -c "INSERT INTO schema_migrations (version) VALUES ('$version')"
    applied=$((applied + 1))
  done
  echo "Migrations up to date ($applied applied)."
}

reset() {
  if [[ "${CONFIRM:-}" != "yes" ]]; then
    read -r -p "Drop database $IIM_DB and ALL its data, then recreate it? Type 'yes': " answer
    [[ "$answer" == "yes" ]] || { echo "Aborted."; exit 1; }
  fi
  dropdb --if-exists "$IIM_DB"
  create
  migrate
}

prune() {
  "${PSQL[@]}" -c "DELETE FROM agent_events WHERE ts < now() - interval '${DAYS:-30} days'"
  echo "Deleted live-monitor events older than ${DAYS:-30} days."
}

case "${1:-}" in
  setup)   create; migrate ;;
  reset)   reset ;;
  prune)   prune ;;
  psql)    exec psql -X -d "$IIM_DB" ;;
  *) echo "usage: $0 setup|reset|prune|psql" >&2; exit 2 ;;
esac
