#!/bin/sh
# Restore drill, weekly from the host's cron (see docs/runbook.md):
#   docker compose run --rm restore-drill restore \
#     && docker compose run --rm restore-verify; \
#   docker compose run --rm restore-drill drop
# "restore" loads the newest dump into a scratch database and unpacks the newest
# Gold backup; restore-verify compares them with the live system; "drop" removes
# the scratch copy. A backup older than BACKUP_MAX_AGE_HOURS (26) fails the drill.
set -eu
: "${DATABASE_URL:?DATABASE_URL is required (the live database, for its server)}"
DIR="${BACKUP_PATH:-/backups}"
DRILL_DB="${DRILL_DB:-finops_restore_drill}"
MAX_AGE_HOURS="${BACKUP_MAX_AGE_HOURS:-26}"
DRILL_GOLD="${DIR}/.drill/gold.duckdb"
# The client tools must not be newer than the server: a newer pg_dump writes
# settings an older server rejects. The postgres image of compose matches; set
# PG_BIN (e.g. /usr/lib/postgresql/16/bin) to choose other tools.
BIN="${PG_BIN:+${PG_BIN}/}"
case "$DRILL_DB" in
  *[!a-z0-9_]* | "") echo "restore drill: DRILL_DB must be lowercase letters, digits, _" >&2; exit 2 ;;
esac
# The same server, other databases: CREATE/DROP DATABASE cannot run in the
# database being dropped, so they go through the maintenance database.
with_db() {
  printf '%s' "$DATABASE_URL" | sed "s#/[^/?]*\([?].*\)\{0,1\}\$#/$1\1#"
}

case "${1:-}" in
  restore)
    DUMP="$(ls -1t "$DIR"/finops-*.dump 2>/dev/null | head -n 1 || true)"
    if [ -z "$DUMP" ]; then
      echo "restore drill: no backup in $DIR" >&2
      exit 1
    fi
    if [ -z "$(find "$DUMP" -mmin -"$((MAX_AGE_HOURS * 60))")" ]; then
      echo "restore drill: newest backup $(basename "$DUMP") is older than ${MAX_AGE_HOURS}h" >&2
      exit 1
    fi
    "${BIN}psql" "$(with_db postgres)" -v ON_ERROR_STOP=1 -q \
      -c "DROP DATABASE IF EXISTS ${DRILL_DB}" -c "CREATE DATABASE ${DRILL_DB}"
    "${BIN}pg_restore" --no-owner --exit-on-error -d "$(with_db "$DRILL_DB")" "$DUMP"
    mkdir -p "$(dirname "$DRILL_GOLD")"
    GOLD="$(ls -1t "$DIR"/gold-*.duckdb.gz 2>/dev/null | head -n 1 || true)"
    if [ -n "$GOLD" ]; then
      gzip -dc "$GOLD" > "$DRILL_GOLD"
    else
      rm -f "$DRILL_GOLD"
    fi
    echo "restore drill: $(basename "$DUMP") restored into ${DRILL_DB}${GOLD:+, $(basename "$GOLD") unpacked}"
    ;;
  drop)
    "${BIN}psql" "$(with_db postgres)" -v ON_ERROR_STOP=1 -q -c "DROP DATABASE IF EXISTS ${DRILL_DB}"
    rm -f "$DRILL_GOLD"
    echo "restore drill: scratch copy removed"
    ;;
  *)
    echo "usage: restore-drill.sh restore|drop" >&2
    exit 2
    ;;
esac
