# Backups

Daily `pg_dump --clean --if-exists` of the sentimentor database, verified (`gzip -t`, minimum
size), kept 7 days locally plus monthlies, and copied to epee01 without `--delete` (epee01 prunes
its own dailies after 30 days). The procedure and restore steps are in `feature-backups.md`;
the amendments are in `bugfixes-updates-dec.md` §6.3.

Every run writes to a `.partial` file and renames it once checked, so a failed run can't damage an
earlier backup. `NAME=something` makes an extra backup that daily pruning leaves alone.

On the Mac, `launchd` runs `ops/deploy/nightly.sh` at 2:00 am, which sends an alert if the backup
fails. Dumps are in `~/hatch/backups`, the log is `~/hatch/logs/backup.log`, and settings are in
`~/hatch/deploy.env`. Installing it is described in `ci-cd-plan.md` §9. To run it now:

    launchctl kickstart "gui/$(id -u)/watch.hatch.backup"

Install on nalu01 (as root):

    install -m 755 ops/backup/sentimentor-backup.sh /usr/local/bin/
    install -m 644 ops/backup/sentimentor-backup.{service,timer} ops/backup/sentimentor-alert@.service /etc/systemd/system/
    install -m 600 ops/backup/sentimentor-backup.env.example /etc/sentimentor-backup.env   # then edit
    systemctl daemon-reload && systemctl enable --now sentimentor-backup.timer
    systemctl start sentimentor-backup.service && journalctl -u sentimentor-backup -n 50

Local dry test (no remote copy): `REMOTE_HOST= LOCAL_DIR=/tmp/sb MIN_BYTES=1000 ops/backup/sentimentor-backup.sh`

Restore drill, quarterly: restore the newest dump into a scratch postgres container and compare
row counts (`urls`, `scrape_results`, `scrape_observations`, `sentiment_runs`) with production.
