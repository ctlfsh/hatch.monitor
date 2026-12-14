# Backups

Daily `pg_dump --clean --if-exists` of the sentimentor database, verified (`gzip -t`, minimum
size), kept 7 days locally plus monthlies, and copied to epee01 without `--delete` (epee01 prunes
its own dailies after 30 days).

Every run writes to a `.partial` file and renames it once checked, so a failed run can't damage an
earlier backup. `NAME=something` makes an extra backup that daily pruning leaves alone.

On the Mac, `launchd` runs `ops/deploy/nightly.sh` at 2:00 am, which sends an alert if the backup
fails. Dumps are in `~/hatch/backups`, the log is `~/hatch/logs/backup.log`, and settings are in
`~/hatch/deploy.env`. To install it and run it once:

    plist=~/Library/LaunchAgents/watch.hatch.backup.plist
    sed "s#@HOME@#$HOME#" ~/hatch/prod/repo/ops/mac/watch.hatch.backup.plist >"$plist"
    launchctl bootstrap "gui/$(id -u)" "$plist"
    launchctl kickstart "gui/$(id -u)/watch.hatch.backup"

Install on nalu01 (as root):

    install -m 755 ops/backup/sentimentor-backup.sh /usr/local/bin/
    install -m 644 ops/backup/sentimentor-backup.{service,timer} ops/backup/sentimentor-alert@.service /etc/systemd/system/
    install -m 600 ops/backup/sentimentor-backup.env.example /etc/sentimentor-backup.env   # then edit
    systemctl daemon-reload && systemctl enable --now sentimentor-backup.timer
    systemctl start sentimentor-backup.service && journalctl -u sentimentor-backup -n 50

Local dry test (no remote copy): `REMOTE_HOST= LOCAL_DIR=/tmp/sb MIN_BYTES=1000 ops/backup/sentimentor-backup.sh`

## Restoring on the Mac

This replaces all data in the live database. A `predeploy-` backup is named after the version being
installed, but holds data from the version before it.

    hatch=~/hatch/src/ops/deploy/compose.sh
    prod=~/hatch/prod
    dump=~/hatch/backups/sentimentor-EXAMPLE.sql.gz
    version=FULL_COMMIT_SHA        # the version that was running when the backup was made

    # 1. Stop everything that writes. Keep a copy of today's data, even if it is broken.
    $hatch prod stop scheduler scraper-worker-1 scraper-worker-2 sentiment-worker coordinator
    CONTAINER=hatch-prod-postgres-1 LOCAL_DIR=~/hatch/backups REMOTE_HOST='' \
        NAME="before-restore-$(date +%Y%m%dT%H%M)" ~/hatch/src/ops/backup/sentimentor-backup.sh

    # 2. Go back to the matching version, if it isn't the one running.
    git -C $prod/repo checkout --quiet --detach "$version"
    echo "IMAGE_TAG=$version" >$prod/release.env
    echo "$version" >$prod/current

    # 3. Replace the data in one transaction: if anything fails, nothing changes.
    { echo 'DROP SCHEMA public CASCADE; CREATE SCHEMA public;'; gunzip -c "$dump"; } |
        $hatch prod exec -T postgres psql -q -U sentimentor -d sentimentor -v ON_ERROR_STOP=1 --single-transaction

    # 4. Start again and check.
    $hatch prod up -d --wait
    curl -s localhost:8000/public/status | jq '{last_scrape_at, sentiment_runs}'

Restore drill, quarterly: restore the newest dump into a scratch postgres container and compare
row counts (`urls`, `scrape_results`, `scrape_observations`, `sentiment_runs`) with production.
