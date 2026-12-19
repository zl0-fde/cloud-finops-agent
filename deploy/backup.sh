#!/bin/sh
# Nightly Postgres backup, run by the "backup" compose service:
#   docker compose run --rm backup
# Writes a compressed custom-format dump to /backups and keeps the last
# BACKUP_KEEP_DAYS days (14 by default). Restore with:
#   docker compose run --rm backup pg_restore --clean --if-exists -d "$DATABASE_URL" /backups/<file>
# and, for real Gold data, stop the API and gunzip gold-<time>.duckdb.gz over the Gold file.
set -eu
: "${DATABASE_URL:?DATABASE_URL is required}"
KEEP="${BACKUP_KEEP_DAYS:-14}"
DIR="${BACKUP_PATH:-/backups}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
TARGET="${DIR}/finops-${STAMP}.dump"
pg_dump --format=custom --compress=6 --no-owner --file="${TARGET}.partial" "$DATABASE_URL"
# Only a complete dump gets the final name, so a failed run never looks like a backup.
mv "${TARGET}.partial" "$TARGET"
# A dump that cannot be listed is not a backup.
pg_restore --list "$TARGET" > /dev/null
# Gold loaded from real bills (BACKUP_GOLD_PATH, e.g. /data/gold/finops.duckdb). The
# billing import replaces the file atomically, so a plain copy is consistent.
if [ -n "${BACKUP_GOLD_PATH:-}" ]; then
  GOLD_TARGET="${DIR}/gold-${STAMP}.duckdb.gz"
  gzip -c "$BACKUP_GOLD_PATH" > "${GOLD_TARGET}.partial"
  mv "${GOLD_TARGET}.partial" "$GOLD_TARGET"
  echo "gold backup written: $(basename "$GOLD_TARGET") ($(du -h "$GOLD_TARGET" | cut -f1))"
fi
find "$DIR" -name 'finops-*.dump' -mtime +"$KEEP" -delete
find "$DIR" -name 'gold-*.duckdb.gz' -mtime +"$KEEP" -delete
find "$DIR" -name '*.partial' -mtime +1 -delete
echo "backup written: $(basename "$TARGET") ($(du -h "$TARGET" | cut -f1))"
