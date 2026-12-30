#!/usr/bin/env bash
# Run the backend tests on PostgreSQL with pgvector, as CI does, on a Linux machine that has neither, without root.
#
#   scripts/test_postgres.sh tests/test_kb_vectors_pg.py -n 2   # pytest, with any arguments
#   scripts/test_postgres.sh --setup                            # build in the background, and return
#   scripts/test_postgres.sh --stop                             # stop its PostgreSQL
#   scripts/test_postgres.sh --run 4 COMMAND...                 # any command, with databases for 4 test workers
#   scripts/test_postgres.sh --run 0 bash -c 'cd frontend && npx playwright test e2e/x.spec.ts'   # the browser suite
#
# The first run builds everything and later ones reuse it. Its database starts from the one CI made on main (the
# artifact `pg-testdb`, read with `gh`), so only newer migrations run here. Without `gh` every migration does: a few
# minutes, or twenty on a busy machine. The build is always a process of its own, so a command that times out loses
# nothing: run it again. When it is not finished within CANOPY_TEST_PG_WAIT seconds (default 100) the script says so and exits 75.
#
# Kept in CANOPY_TEST_PG_HOME (default ~/.cache/canopy-web-tests), shared by every checkout; delete it to start over:
#   server-<hash>  PostgreSQL from conda-forge, pgvector built from its own release
#   pg             the data. The server listens on a socket only its owner can reach, never on the network
#   schema-<hash>  the migrations the database `migrated_<hash>` was made from
# Each run gets its own copies of the migrated database, named after its checkout, and drops them when it ends.
set -euo pipefail

# As in CI's pgvector/pgvector:pg18 image. That tag moves: a CI log's "starting PostgreSQL" line has the first.
POSTGRES=18.7 PGVECTOR=1.0.0
PGVECTOR_SHA256=4c51677b5620bce4544f06b34e354805ce05662be58927ae6119ce54c4d15952
MICROMAMBA=https://github.com/mamba-org/micromamba-releases/releases/download/2.10.0-1/micromamba-linux-64
MICROMAMBA_SHA256=73ffc9f5294c552c6abf3c647a014e3076a19e6dccd01286302e923a1cba9d1d
KEEP_SCHEMAS=4

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
ROOT=${CANOPY_TEST_PG_HOME:-$HOME/.cache/canopy-web-tests}
WAIT=${CANOPY_TEST_PG_WAIT:-100}
cd "$REPO"

if [ "$(uname -sm)" != "Linux x86_64" ]; then
  echo "This is for 64-bit Intel Linux. Elsewhere start pgvector/pgvector:pg18 with Docker (config/settings/pgtest.py)." >&2
  exit 2
fi

hash_of() { sha256sum | cut -c1-12; }
sums_of() { git ls-files -zco --exclude-standard -- "$@" | sort -zu | xargs -0 sha256sum 2>/dev/null || true; }
server=$ROOT/server-$(echo "$POSTGRES $PGVECTOR" | hash_of)
migrations=$(sums_of ':(glob)apps/**/migrations/*.py' ':(glob)sdk/python/src/**/migrations/*.py')
# What decides the migrated database: CI's list, in .github/actions/postgres-test-db/action.yml.
schema=$({ echo "$migrations"; sums_of ':(glob)config/settings/*.py' uv.lock pyproject.toml; } | hash_of)
migrated=migrated_$schema
log=$ROOT/setup-$schema.log
socket=$ROOT/socket

on_database() { # NAME COMMAND...
  DATABASE_URL="postgres://postgres@localhost/$1" PG_TEST_SOCKET=$socket DJANGO_SETTINGS_MODULE=config.settings.pgtest \
    "${@:2}"
}
sql() { "$server/bin/psql" -h "$socket" -U postgres -d postgres -v ON_ERROR_STOP=1 -qtAc "$1"; }
exists() { [ "$(sql "SELECT 1 FROM pg_database WHERE datname = '$1'")" = 1 ]; }
drop_all() { # PATTERN of database names
  local name
  for name in $(sql "SELECT datname FROM pg_database WHERE datname LIKE '$1'"); do
    sql "DROP DATABASE IF EXISTS \"$name\" WITH (FORCE)" 2>/dev/null
  done
}

install_server() {
  local conda=(create --no-rc --yes --quiet --root-prefix "$ROOT/mamba" --override-channels --strict-channel-priority -c conda-forge)
  local new=$ROOT/new
  rm -rf "$new" "$server"
  mkdir -p "$new/source"
  curl -sSfL --retry 3 -o "$new/micromamba" "$MICROMAMBA"
  curl -sSfL --retry 3 -o "$new/pgvector.tgz" "https://github.com/pgvector/pgvector/archive/refs/tags/v$PGVECTOR.tar.gz"
  printf '%s  %s\n' "$MICROMAMBA_SHA256" "$new/micromamba" "$PGVECTOR_SHA256" "$new/pgvector.tgz" | sha256sum -c --quiet
  chmod +x "$new/micromamba"
  "$new/micromamba" "${conda[@]}" --prefix "$server" "postgresql=$POSTGRES"
  # The compiler is a gigabyte, so it is not kept. PostgreSQL's headers there expect this old C library's.
  "$new/micromamba" "${conda[@]}" --prefix "$new/compiler" gcc_linux-64 sysroot_linux-64=2.17 make
  tar -xzf "$new/pgvector.tgz" -C "$new/source" --strip-components=1
  PATH=$new/compiler/bin:$PATH make -s -C "$new/source" install with_llvm=no OPTFLAGS= \
    PG_CONFIG="$server/bin/pg_config" CC="$new/compiler/bin/x86_64-conda-linux-gnu-gcc"
  rm -rf "$new" "$ROOT/mamba"
  touch "$server/.done"
}

start_postgres() (
  # Two sessions may both find it stopped.
  exec 7>"$ROOT/start.lock"
  flock 7
  "$server/bin/pg_ctl" -D "$ROOT/pg" status >/dev/null 2>&1 && exit
  # It does not wait for the disk, so what a restart of the machine cut short is not to be trusted.
  local boot=/proc/sys/kernel/random/boot_id
  if [ -e "$ROOT/pg/PG_VERSION" ] && ! cmp -s "$boot" "$ROOT/pg/boot_id" &&
    ! "$server/bin/pg_controldata" "$ROOT/pg" | grep -q 'cluster state: *shut down$'; then
    rm -rf "$ROOT/pg"
  fi
  if [ ! -e "$ROOT/pg/PG_VERSION" ]; then
    rm -rf "$ROOT/pg" "$ROOT/pg.new"
    "$server/bin/initdb" -D "$ROOT/pg.new" -U postgres --auth=trust --encoding=UTF8 --locale=C.UTF-8 >/dev/null
    # Test data only: speed over surviving a crash.
    cat >>"$ROOT/pg.new/postgresql.conf" <<CONF
listen_addresses = ''
unix_socket_directories = '$socket'
unix_socket_permissions = 0700
max_connections = 200
fsync = off
synchronous_commit = off
full_page_writes = off
jit = off
autovacuum = off
CONF
    mv "$ROOT/pg.new" "$ROOT/pg"
  fi
  mkdir -p -m 700 "$socket"
  cat "$boot" >"$ROOT/pg/boot_id"
  "$server/bin/pg_ctl" -D "$ROOT/pg" -l "$ROOT/postgres.log" -w start 7>&- 8>&- 9>&- >/dev/null
)

closest() { # The newest migrated database whose every migration this checkout has, unchanged
  local file
  for file in $(ls -t "$ROOT"/schema-* 2>/dev/null); do
    if exists "migrated_${file##*-}" && [ -z "$(LC_ALL=C comm -23 <(LC_ALL=C sort "$file") <(echo "$migrations" | LC_ALL=C sort))" ]; then
      echo "migrated_${file##*-}"
      return
    fi
  done
}

from_ci() ( # Main's newest migrated database whose commit this checkout has, as one of ours. Without one, no harm done.
  command -v gh >/dev/null || exit
  made=$ROOT/from-ci
  repo=dimagi-internal/canopy-web   # whatever `origin` is: every checkout on this machine shares what comes from here
  # Only what a push to main of that repository made: a pull request, a fork's too, may upload one of this name.
  runs=$(timeout 30 gh api "repos/$repo/actions/artifacts?name=pg-testdb&per_page=100" --jq '.artifacts[]
    | select((.expired | not) and .workflow_run.head_branch == "main"
      and .workflow_run.head_repository_id == .workflow_run.repository_id)
    | "\(.workflow_run.id) \(.workflow_run.head_sha)"') || exit
  found=
  while read -r run sha; do
    if git merge-base --is-ancestor "$sha" HEAD 2>/dev/null; then
      [ "$(timeout 30 gh api "repos/$repo/actions/runs/$run" --jq .event </dev/null)" = push ] && found=$run && break
    fi
  done <<<"$runs"
  [ -n "$found" ] || exit
  rm -rf "$made"
  timeout 60 gh run download "$found" --repo "$repo" --name pg-testdb --dir "$made" || exit
  name=$(hash_of <"$made/testdb.schema") || exit
  sql "DROP DATABASE IF EXISTS building WITH (FORCE)" 2>/dev/null
  sql "CREATE DATABASE building" || exit
  "$server/bin/pg_restore" -h "$socket" -U postgres -d building --no-owner --exit-on-error "$made/testdb.dump" || exit
  sql "DROP DATABASE IF EXISTS \"migrated_$name\" WITH (FORCE)" 2>/dev/null
  sql "ALTER DATABASE building RENAME TO \"migrated_$name\"" || exit
  mv "$made/testdb.schema" "$ROOT/schema-$name"
  rm -rf "$made"
)

migrate_from() { # DATABASE
  sql "DROP DATABASE IF EXISTS building WITH (FORCE)" 2>/dev/null
  sql "CREATE DATABASE building TEMPLATE \"$1\""
  on_database building uv run --quiet --extra dev python manage.py migrate --noinput
}

build() { # Each step is skipped when done, and one that was interrupted leaves nothing a later run would trust.
  if [ ! -e "$server/.done" ]; then
    echo "1/2 PostgreSQL and pgvector (about 200 MB to download)"
    install_server
  fi
  start_postgres
  exists "$migrated" && return
  local from
  from=$(closest)
  if [ -z "$from" ]; then
    echo "2/2 The test database: asking for the one CI made"
    from_ci || true
    from=$(closest)
  fi
  if [ -n "$from" ]; then echo "2/2 The test database: the migrations $from lacks"; else
    echo "2/2 The test database: every migration, a few minutes"
  fi
  migrate_from "${from:-template1}" || { [ -n "$from" ] && migrate_from template1; }
  echo "$migrations" >"$ROOT/schema-$schema"
  sql "ALTER DATABASE building RENAME TO \"$migrated\""
  local old
  for old in $(ls -t "$ROOT"/schema-* | tail -n +$((KEEP_SCHEMAS + 1))); do
    # One being copied right now refuses, and goes next time.
    sql "DROP DATABASE IF EXISTS \"migrated_${old##*-}\"" 2>/dev/null && rm -f "$old"
  done
}

ready() { [ -e "$server/.done" ] && [ -e "$ROOT/pg/PG_VERSION" ] && start_postgres && exists "$migrated"; }

mkdir -p -m 700 "$ROOT"

case "${1:-}" in
  --migrations) # for scripts/ci_postgres_test_db.sh: what the database it saves was made from
    echo "$migrations"
    exit
    ;;
  --stop)
    for lock in "$ROOT"/cw_*.lock; do
      [ ! -e "$lock" ] || flock -n "$lock" true || { echo "A test run is using it; not stopped." >&2; exit 1; }
    done
    "$server/bin/pg_ctl" -D "$ROOT/pg" status >/dev/null 2>&1 || { echo "It is not running."; exit; }
    exec "$server/bin/pg_ctl" -D "$ROOT/pg" -m fast stop
    ;;
  --is-set-up) # for scripts/ci_local.py: is there a server here at all?
    [ -e "$server/.done" ]
    exit
    ;;
  --build) # what the background process runs; not for people
    exec 9>"$ROOT/build.lock"
    flock 9
    trap 'echo $? >"$log.status"' EXIT
    build
    echo "Ready."
    exit
    ;;
esac

if ! ready; then
  rm -f "$log.status"
  # Through a subshell, so it is nobody's child: whatever stops this command does not stop the build. One build at
  # a time; a second waits for the first and then finds its work done.
  (setsid nohup "$REPO/scripts/test_postgres.sh" --build >"$log" 2>&1 </dev/null &)
  echo "Building the test database in the background. Its log: $log" >&2
  [ "${1:-}" = --setup ] && exit
  for ((s = 0; s < WAIT; s++)); do
    [ -s "$log.status" ] && break
    sleep 1
  done
  if ! ready; then
    if [ -s "$log.status" ]; then
      tail -n 40 "$log" >&2
      echo "The build failed. Its log: $log" >&2
      exit 1
    fi
    echo "Still building after $WAIT seconds: $(tail -n 1 "$log"). It carries on; run this again." >&2
    exit 75
  fi
fi
if [ "${1:-}" = --setup ]; then
  echo "Ready."
  exit
fi

if [ "${1:-}" = --run ]; then
  workers=$2
  shift 2
else
  workers=$(printf '%s\n' "$@" | sed -nE 's/^(-n|--numprocesses)=?([0-9]+)$/\2/p; /^(-n|--numprocesses)$/{n;p}' | tail -n 1)
  [ "${workers:-0}" -ge 0 ] 2>/dev/null || { echo "Give -n a number: each worker has a database made for it." >&2; exit 2; }
  set -- uv run --extra dev pytest --ds=config.settings.pgtest --reuse-db --migrations "$@"
fi

# One run at a time in a checkout. The lock is held as long as anything the run started is alive.
mine=cw_$(echo "$REPO" | hash_of)
exec 8>"$ROOT/$mine.lock"
flock -n 8 || {
  echo "Another run of this checkout is going; waiting for it." >&2
  flock 8
}
# What killed runs left: the databases of a checkout whose lock nobody holds.
for lock in "$ROOT"/cw_*.lock; do
  name=$(basename "$lock" .lock)
  [ "$name" = "$mine" ] || (
    flock -n 6 && drop_all "test\\_$name%"
  ) 6>>"$lock" || true
done
trap 'drop_all "test\\_$mine%"' EXIT
drop_all "test\\_$mine%"
sql "CREATE DATABASE \"test_$mine\" TEMPLATE \"$migrated\""
for ((i = 0; i < ${workers:-0}; i++)); do
  sql "CREATE DATABASE \"test_${mine}_gw$i\" TEMPLATE \"$migrated\""
done
# The browser suite's server takes a whole address (frontend/e2e/backend.sh).
E2E_DATABASE_URL="postgres://postgres@/$socket/test_$mine" on_database "$mine" "$@"
