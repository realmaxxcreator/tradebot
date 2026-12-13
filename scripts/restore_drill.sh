#!/bin/sh
# Backup restore drill: makes a fresh encrypted backup, restores it into a throwaway database,
# compares the table count with the live database, then drops the throwaway database.
# Run:  docker compose run --rm --entrypoint sh backup /scripts/restore_drill.sh
set -eu
command -v openssl >/dev/null 2>&1 || apk add --no-cache openssl >/dev/null 2>&1
DIR="${BACKUP_DIR:-/backups}"; TEST=tradebot_restore_drill
BACKUP_ONCE=1 sh /scripts/backup.sh
f=$(ls -1t "$DIR"/*.enc | head -n 1)
echo "restoring $f into $TEST ..."
psql -q -h "${PGHOST:-db}" -U "${PGUSER:-tradebot}" -d postgres -c "DROP DATABASE IF EXISTS $TEST" -c "CREATE DATABASE $TEST"
openssl enc -d -aes-256-cbc -pbkdf2 -pass env:TB_BACKUP_PASSPHRASE -in "$f" | gunzip \
  | psql -q -h "${PGHOST:-db}" -U "${PGUSER:-tradebot}" -d "$TEST" >/dev/null 2>&1 || true
count() { psql -tA -h "${PGHOST:-db}" -U "${PGUSER:-tradebot}" -d "$1" -c \
  "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'"; }
live=$(count "${PGDATABASE:-tradebot}"); restored=$(count "$TEST")
psql -q -h "${PGHOST:-db}" -U "${PGUSER:-tradebot}" -d postgres -c "DROP DATABASE $TEST"
echo "tables: live=$live restored=$restored"
if [ "$live" = "$restored" ] && [ "$live" -gt 0 ]; then echo "RESTORE DRILL: PASS"; else echo "RESTORE DRILL: FAIL" >&2; exit 1; fi
