#!/usr/bin/env bash
# Builds CI's PostgreSQL test database (.github/actions/postgres-test-db): restore the cached
# dump, apply the migrations it lacks, clone one copy per xdist worker.
#
#   HIT           "true" when the dump matches this tree's migrations exactly
#   MATCHED       the cache key the dump came from; empty when there is none
#   FROM_NOTHING  "true" on a push to main: replay every migration (the proof that the whole
#                 graph applies on the production engine) and write the dump
#   WORKERS       how many xdist workers need a copy
set -euo pipefail

export PGPASSWORD=postgres
export DATABASE_URL=postgres://postgres:postgres@localhost:5432/test_canopy_web
export DJANGO_SETTINGS_MODULE=config.settings.pgtest

sql() { psql -q -h localhost -U postgres "$@"; }
# pg_dump and pg_restore from the service's own image: a dump written by a newer client
# carries settings an older server refuses.
pgc() { docker run --rm --network host -e PGPASSWORD -v /tmp:/tmp pgvector/pgvector:pg18 "$@"; }
fresh() {
  sql -c "DROP DATABASE IF EXISTS test_canopy_web"
  sql -c "CREATE DATABASE test_canopy_web"
}

# A throwaway database: durability buys nothing.
for setting in "fsync = off" "synchronous_commit = off" "full_page_writes = off" "jit = off" "autovacuum = off"; do
  sql -c "ALTER SYSTEM SET $setting"
done
sql -c "SELECT pg_reload_conf()" > /dev/null

fresh
restored=false
if [ -n "${MATCHED:-}" ] && [ "${FROM_NOTHING:-false}" != "true" ]; then
  if pgc pg_restore -h localhost -U postgres -d test_canopy_web -j 4 --no-owner --exit-on-error /tmp/testdb.dump; then
    restored=true
    echo "::notice::Restored the migrated test DB ($MATCHED)."
  else
    # A dump that will not restore must not eject the queue: replay the migrations instead.
    echo "::warning::The cached test DB dump failed to restore; replaying every migration instead."
    fresh
  fi
fi

if [ "$restored" != "true" ] || [ "${HIT:-}" != "true" ]; then
  if ! uv run python manage.py migrate --noinput; then
    [ "$restored" = "true" ] || exit 1
    echo "::warning::The migrations would not apply onto the older dump; replaying every migration instead."
    fresh
    uv run python manage.py migrate --noinput
  fi
fi

if [ "${FROM_NOTHING:-false}" = "true" ]; then
  pgc pg_dump -h localhost -U postgres -Fc -f /tmp/testdb.dump test_canopy_web
  # For scripts/test_postgres.sh, which starts a new machine's database from this one.
  scripts/test_postgres.sh --migrations > /tmp/testdb.schema
fi

# A file copy each, not a migration replay; `--reuse-db` picks them up by name.
for i in $(seq 0 $((${WORKERS:-0} - 1))); do
  sql -c "CREATE DATABASE test_canopy_web_gw$i TEMPLATE test_canopy_web"
done
