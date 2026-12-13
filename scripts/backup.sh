#!/bin/sh
# Encrypted daily PostgreSQL backups (AES-256, passphrase from TB_BACKUP_PASSPHRASE), 14 kept.
# Runs inside the `backup` service. BACKUP_ONCE=1 makes a single backup and exits.
# Restore: see docs/RUNBOOK.md ("Restore a backup").
set -eu
command -v openssl >/dev/null 2>&1 || apk add --no-cache openssl >/dev/null 2>&1 || {
  echo "openssl is not available: refusing to write unencrypted backups" >&2; exit 1; }
[ -n "${TB_BACKUP_PASSPHRASE:-}" ] || { echo "TB_BACKUP_PASSPHRASE is not set" >&2; exit 1; }
DIR="${BACKUP_DIR:-/backups}"
mkdir -p "$DIR"
while true; do
  f="$DIR/tradebot_$(date -u +%Y%m%d_%H%M%S).sql.gz.enc"
  # dump to a file first: in a pipe a failed pg_dump would still look like a successful backup
  if pg_dump -h "${PGHOST:-db}" -U "${PGUSER:-tradebot}" "${PGDATABASE:-tradebot}" > "$f.sql" \
      && [ -s "$f.sql" ] && gzip -c "$f.sql" \
      | openssl enc -aes-256-cbc -pbkdf2 -salt -pass env:TB_BACKUP_PASSPHRASE -out "$f.tmp"; then
    mv "$f.tmp" "$f"
    echo "backup written: $f ($(wc -c < "$f") bytes)"
  else
    rm -f "$f.tmp"; echo "backup FAILED" >&2
    [ "${BACKUP_ONCE:-0}" = "1" ] && { rm -f "$f.sql"; exit 1; }
  fi
  rm -f "$f.sql"
  ls -1t "$DIR"/*.enc 2>/dev/null | tail -n +15 | xargs -r rm -f
  [ "${BACKUP_ONCE:-0}" = "1" ] && exit 0
  sleep 86400
done
