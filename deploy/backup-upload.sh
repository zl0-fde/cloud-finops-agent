#!/bin/sh
# Copies the local dumps written by backup.sh to object storage, so a lost disk
# does not take the backups with it. Run after the backup:
#   docker compose run --rm backup && docker compose run --rm backup-upload
# BACKUP_S3_URI         s3://bucket/prefix (required)
# BACKUP_S3_ENDPOINT    endpoint URL for S3-compatible storage (MinIO, R2, ...); optional
# Credentials come from the usual AWS variables or an instance role; never from this file.
# Only new dumps are uploaded ("sync" without --delete), so expiry is left to the
# bucket's lifecycle rule and a local cleanup never removes an offsite copy.
set -eu
: "${BACKUP_S3_URI:?BACKUP_S3_URI is required, e.g. s3://my-bucket/finops}"
DIR="${BACKUP_PATH:-/backups}"
set -- s3 sync "$DIR" "$BACKUP_S3_URI" --exclude '*' --include 'finops-*.dump' --include 'gold-*.duckdb.gz' --only-show-errors
if [ -n "${BACKUP_S3_ENDPOINT:-}" ]; then
  set -- --endpoint-url "$BACKUP_S3_ENDPOINT" "$@"
fi
aws "$@"
echo "backups synced to ${BACKUP_S3_URI}"
