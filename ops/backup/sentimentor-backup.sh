#!/bin/bash
# Sentimentor v2 PostgreSQL backup: pg_dump → gzip → verify → optional rsync to epee01.
# Implements feature-backups.md with the amendments in bugfixes-updates-dec.md §6.3.
# Every setting can be overridden from the environment (systemd: EnvironmentFile=/etc/sentimentor-backup.env).
set -euo pipefail

CONTAINER="${CONTAINER:-sentimentor-v2-postgres-1}"
DB_NAME="${DB_NAME:-sentimentor}"
DB_USER="${DB_USER:-sentimentor}"
LOCAL_DIR="${LOCAL_DIR:-/backups/sentimentor}"
REMOTE_USER="${REMOTE_USER:-}"
REMOTE_HOST="${REMOTE_HOST:-}"
REMOTE_DIR="${REMOTE_DIR:-/backups/sentimentor}"
SSH_KEY="${SSH_KEY:-/root/.ssh/sentimentor_backup}"
DAILY_KEEP="${DAILY_KEEP:-7}"
REMOTE_DAILY_KEEP="${REMOTE_DAILY_KEEP:-30}"
MIN_BYTES="${MIN_BYTES:-1000000}"
DOCKER="${DOCKER:-docker}"

DAY=$(date +%d)
FILEPATH="${LOCAL_DIR}/sentimentor-${NAME:-$(date +%Y-%m-%d)}.sql.gz"
PARTIAL="${FILEPATH}.partial"

echo "=== Sentimentor backup started: $(date) ==="
mkdir -p "${LOCAL_DIR}"

# A failed dump must never leave a partial file behind that looks like a good backup.
trap 'rm -f "${PARTIAL}"; echo "Backup FAILED; partial file removed" >&2' ERR

# --clean --if-exists: restores into a fresh volume whether or not init.sql already ran.
"${DOCKER}" exec "${CONTAINER}" pg_dump --clean --if-exists -U "${DB_USER}" "${DB_NAME}" | gzip > "${PARTIAL}"

gzip -t "${PARTIAL}"
SIZE=$(wc -c < "${PARTIAL}" | tr -d ' ')
if [ "${SIZE}" -lt "${MIN_BYTES}" ]; then
    echo "Dump is only ${SIZE} bytes (< MIN_BYTES=${MIN_BYTES}); treating as a failure" >&2
    false
fi
mv "${PARTIAL}" "${FILEPATH}"
trap - ERR
echo "Dump written and verified: ${FILEPATH} (${SIZE} bytes)"

if [ "${DAY}" = "01" ] && [ -z "${NAME:-}" ]; then
    MONTHLY_FILE="${LOCAL_DIR}/sentimentor-monthly-$(date +%Y-%m).sql.gz"
    cp "${FILEPATH}" "${MONTHLY_FILE}"
    echo "Monthly backup saved: ${MONTHLY_FILE}"
fi

if [ -n "${REMOTE_HOST}" ]; then
    SSH="ssh -i ${SSH_KEY} -o StrictHostKeyChecking=accept-new"
    # No --delete: epee01 is the independent copy and must not mirror local deletions.
    rsync -az --exclude 'sentimentor-predeploy-*' --exclude '*.partial' -e "${SSH}" "${LOCAL_DIR}/" "${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/"
    echo "Synced to ${REMOTE_HOST}:${REMOTE_DIR}"
    ${SSH} "${REMOTE_USER}@${REMOTE_HOST}" \
        "find '${REMOTE_DIR}' -name 'sentimentor-2*.sql.gz' -mtime +${REMOTE_DAILY_KEEP} -delete"
    echo "Pruned remote daily backups older than ${REMOTE_DAILY_KEEP} days"
else
    echo "REMOTE_HOST unset; skipping remote sync"
fi

find "${LOCAL_DIR}" -name "sentimentor-[0-9][0-9][0-9][0-9]-*.sql.gz" -mtime +"${DAILY_KEEP}" -delete
find "${LOCAL_DIR}" -name 'sentimentor-predeploy-*.sql.gz' | sort -r | tail -n +11 | while read -r old; do
    rm -f "${old}"
done
echo "Pruned local daily backups older than ${DAILY_KEEP} days"

echo "=== Backup complete: $(date) ==="
