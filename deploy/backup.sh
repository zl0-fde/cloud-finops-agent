#!/bin/sh
# Nightly Postgres backup, run by the "backup" compose service:
#   docker compose run --rm backup
# Writes a compressed custom-format dump to /backups and keeps the last
# BACKUP_KEEP_DAYS days (14 by default). Restore with:
#   docker compose run --rm backup pg_restore --clean --if-exists -d "$DATABASE_URL" /backups/<file>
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
find "$DIR" -name 'finops-*.dump' -mtime +"$KEEP" -delete
find "$DIR" -name '*.partial' -mtime +1 -delete
echo "backup written: $(basename "$TARGET") ($(du -h "$TARGET" | cut -f1))"
