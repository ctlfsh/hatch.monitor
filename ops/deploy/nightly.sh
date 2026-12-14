#!/usr/bin/env bash
# Back up the live database, and send an alert if that fails. Started daily by launchd or systemd.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=${HATCH_ROOT:-$(cd "$here/../../.." && pwd)}
set -a
# shellcheck source=/dev/null
source "$root/deploy.env"
set +a

find "$root/logs" -name 'deploy-*' -mtime +30 -delete || true

# launchd won't start tomorrow's backup while a hung one is still running
if CONTAINER=$BACKUP_CONTAINER LOCAL_DIR=$root/backups timeout --kill-after=60 1800 "$here/../backup/sentimentor-backup.sh"; then exit 0; fi
if [[ -n ${ALERT_URL:-} ]]; then
    curl -fsS -o /dev/null -H "Title: The daily backup failed" -H "Priority: high" \
        -d "The log is in $root/logs/backup.log on $(hostname -s)." "$ALERT_URL" || true
fi
exit 1
