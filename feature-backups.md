# Sentimentor v2 — Database Backup System

This document covers setting up automated daily PostgreSQL backups from nalu01 to epee01, with a 7-day daily retention policy and monthly backups kept on the 1st of each month. It also covers how to verify backups and perform a full restore, both in a test environment and for real.

---

## Overview

- **What is backed up:** The `sentimentor` PostgreSQL database (all tables, indexes, materialized views)
- **How:** `pg_dump` runs inside the postgres container, piped to a gzip file on the host
- **When:** Daily at 2:00 AM via a systemd timer on nalu01
- **Where backups go:**
  - Local: `/backups/sentimentor/` on nalu01 (kept as a staging area)
  - Remote: `/backups/sentimentor/` on epee01 via `rsync` over SSH
- **Retention:**
  - Daily backups: 7 days
  - Monthly backups: taken on the 1st of each month, kept indefinitely (or until you manually prune)
- **Failure handling:** All output logged to journald, viewable with `journalctl`

---

## Part 1: One-Time Setup

### Step 1: Create the local backup directory on nalu01

```bash
sudo mkdir -p /backups/sentimentor
sudo chown $USER:$USER /backups/sentimentor
```

### Step 2: Create the backup directory on epee01

SSH into epee01 and run:

```bash
sudo mkdir -p /backups/sentimentor
sudo chown $USER:$USER /backups/sentimentor
```

Then exit back to nalu01.

### Step 3: Generate an SSH key on nalu01 for passwordless transfer

This key is used exclusively for backup transfers. Run on nalu01:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/sentimentor_backup -C "sentimentor-backup@nalu01" -N ""
```

- `-f ~/.ssh/sentimentor_backup` — saves the key to a dedicated file, not your default key
- `-N ""` — no passphrase, required for unattended use by systemd

### Step 4: Copy the public key to epee01

```bash
ssh-copy-id -i ~/.ssh/sentimentor_backup.pub <your-user>@epee01
```

Replace `<your-user>` with your username on epee01. You'll be prompted for your epee01 password once. After this, no password is needed.

Test it:

```bash
ssh -i ~/.ssh/sentimentor_backup <your-user>@epee01 "echo ok"
```

Expected output: `ok`

### Step 5: Write the backup script

Create the script at `/usr/local/bin/sentimentor-backup.sh`:

```bash
sudo vim /usr/local/bin/sentimentor-backup.sh
```

Paste the following (edit the variables at the top to match your setup):

```bash
#!/bin/bash
set -euo pipefail

# ── Configuration ─────────────────────────────────────────────────────────────
CONTAINER="sentimentor-v2-postgres-1"
DB_NAME="sentimentor"
DB_USER="sentimentor"
LOCAL_DIR="/backups/sentimentor"
REMOTE_USER="<your-user>"
REMOTE_HOST="epee01"
REMOTE_DIR="/backups/sentimentor"
SSH_KEY="/home/<your-user>/.ssh/sentimentor_backup"
DAILY_KEEP=7
# ──────────────────────────────────────────────────────────────────────────────

DATE=$(date +%Y-%m-%d)
DAY=$(date +%d)
FILENAME="sentimentor-${DATE}.sql.gz"
FILEPATH="${LOCAL_DIR}/${FILENAME}"

echo "=== Sentimentor backup started: $(date) ==="

# Dump from inside the postgres container
docker exec "${CONTAINER}" pg_dump -U "${DB_USER}" "${DB_NAME}" | gzip > "${FILEPATH}"
echo "Dump written: ${FILEPATH} ($(du -sh "${FILEPATH}" | cut -f1))"

# If today is the 1st, also save as a monthly backup
if [ "${DAY}" = "01" ]; then
    MONTHLY=$(date +%Y-%m)
    MONTHLY_FILE="${LOCAL_DIR}/sentimentor-monthly-${MONTHLY}.sql.gz"
    cp "${FILEPATH}" "${MONTHLY_FILE}"
    echo "Monthly backup saved: ${MONTHLY_FILE}"
fi

# Sync everything to epee01
rsync -az --delete \
    -e "ssh -i ${SSH_KEY} -o StrictHostKeyChecking=no" \
    "${LOCAL_DIR}/" \
    "${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/"
echo "Synced to ${REMOTE_HOST}:${REMOTE_DIR}"

# Prune daily backups older than DAILY_KEEP days (monthly files are not touched)
find "${LOCAL_DIR}" -name "sentimentor-[0-9][0-9][0-9][0-9]-*.sql.gz" \
    -mtime +${DAILY_KEEP} -delete
echo "Pruned daily backups older than ${DAILY_KEEP} days"

echo "=== Backup complete: $(date) ==="
```

Save and close. Make it executable:

```bash
sudo chmod +x /usr/local/bin/sentimentor-backup.sh
```

**Fill in the two variables before continuing:**
- `REMOTE_USER` — your username on epee01
- `SSH_KEY` — full path to the key, e.g. `/home/james/.ssh/sentimentor_backup`

### Step 6: Test the script manually

Run it once before setting up the timer to confirm everything works end-to-end:

```bash
sudo /usr/local/bin/sentimentor-backup.sh
```

Expected output:
```
=== Sentimentor backup started: Sun May 4 02:00:00 UTC 2026 ===
Dump written: /backups/sentimentor/sentimentor-2026-05-04.sql.gz (2.3M)
Synced to epee01:/backups/sentimentor
Pruned daily backups older than 7 days
=== Backup complete: Sun May 4 02:00:01 UTC 2026 ===
```

Confirm the file landed on epee01:

```bash
ssh -i ~/.ssh/sentimentor_backup <your-user>@epee01 "ls -lh /backups/sentimentor/"
```

### Step 7: Create the systemd service unit

```bash
sudo vim /etc/systemd/system/sentimentor-backup.service
```

Paste:

```ini
[Unit]
Description=Sentimentor v2 PostgreSQL backup
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/sentimentor-backup.sh
StandardOutput=journal
StandardError=journal
SyslogIdentifier=sentimentor-backup
```

### Step 8: Create the systemd timer unit

```bash
sudo vim /etc/systemd/system/sentimentor-backup.timer
```

Paste:

```ini
[Unit]
Description=Run Sentimentor backup daily at 2 AM

[Timer]
OnCalendar=*-*-* 02:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

`Persistent=true` means if the machine was off at 2 AM, the backup runs immediately when it next boots.

### Step 9: Enable and start the timer

```bash
sudo systemctl daemon-reload
sudo systemctl enable sentimentor-backup.timer
sudo systemctl start sentimentor-backup.timer
```

Confirm the timer is active:

```bash
systemctl status sentimentor-backup.timer
```

You should see `Active: active (waiting)` and the next trigger time listed.

---

## Part 2: Checking Backup Logs

### View the last backup run

```bash
journalctl -u sentimentor-backup.service -n 50
```

### Watch a backup run in real time (useful when testing)

```bash
journalctl -u sentimentor-backup.service -f
```

Then in another terminal: `sudo systemctl start sentimentor-backup.service`

### List all past backup runs and their exit status

```bash
journalctl -u sentimentor-backup.service --no-pager | grep -E "started|complete|ERROR|Failed"
```

### Check what's in the backup directory

On nalu01:
```bash
ls -lh /backups/sentimentor/
```

On epee01:
```bash
ssh -i ~/.ssh/sentimentor_backup <your-user>@epee01 "ls -lh /backups/sentimentor/"
```

---

## Part 3: Restore Walkthrough

There are two restore scenarios covered here:

- **Test restore** — restore into a throwaway Docker container to verify the backup is valid without touching production
- **Real restore** — restore into the live production database after a data loss event

---

### Restore: Test (verify a backup without touching production)

Do this regularly — at minimum after any major schema change — to confirm your backups are actually usable.

#### Step 1: Copy the backup file to your local machine (or work on nalu01)

If working on a separate machine, copy the file first:

```bash
scp <your-user>@nalu01:/backups/sentimentor/sentimentor-2026-05-04.sql.gz ./
```

Or just work directly on nalu01.

#### Step 2: Start a throwaway Postgres container

```bash
docker run -d \
  --name sentimentor-restore-test \
  -e POSTGRES_DB=sentimentor \
  -e POSTGRES_USER=sentimentor \
  -e POSTGRES_PASSWORD=testpassword \
  postgres:16
```

Wait a few seconds for it to initialize:

```bash
docker exec sentimentor-restore-test pg_isready -U sentimentor
```

Repeat until it says `accepting connections`.

#### Step 3: Restore the dump into the test container

```bash
gunzip -c /backups/sentimentor/sentimentor-2026-05-04.sql.gz | \
  docker exec -i sentimentor-restore-test \
  psql -U sentimentor -d sentimentor
```

#### Step 4: Verify the data looks right

```bash
docker exec -it sentimentor-restore-test \
  psql -U sentimentor -d sentimentor -c "
    SELECT
      (SELECT COUNT(*) FROM urls) AS urls,
      (SELECT COUNT(*) FROM scrape_results) AS scrape_results,
      (SELECT COUNT(*) FROM sentiment_runs) AS sentiment_runs,
      (SELECT COUNT(*) FROM jobs) AS jobs;
  "
```

Compare the counts to what your `/status` endpoint reports in production. They should match (accounting for any scraping that happened after the backup was taken).

Also spot-check a few rows:

```bash
docker exec -it sentimentor-restore-test \
  psql -U sentimentor -d sentimentor -c "
    SELECT url, label, score FROM mv_latest_sentiment LIMIT 10;
  "
```

#### Step 5: Tear down the test container

```bash
docker rm -f sentimentor-restore-test
```

---

### Restore: Real (production data loss)

Use this when you need to restore the live system. This assumes nalu01 is operational but the database volume is lost or corrupted.

#### Step 1: Stop all services that write to the database

```bash
cd /path/to/sentimentor-v2
docker compose down
```

This stops the coordinator, workers, and postgres. Do not start them again until the restore is complete.

#### Step 2: Identify which backup to restore

List available backups:

```bash
ls -lht /backups/sentimentor/
```

Pick the most recent daily backup, or a specific date if you're rolling back to a known-good state.

If the local backup directory is also lost (e.g. disk failure), pull from epee01:

```bash
scp -i ~/.ssh/sentimentor_backup \
  <your-user>@epee01:/backups/sentimentor/sentimentor-2026-05-04.sql.gz \
  /backups/sentimentor/
```

#### Step 3: Wipe the old database volume

```bash
docker volume rm sentimentor-v2_postgres_data
```

If Docker says the volume is in use, confirm all containers are stopped:

```bash
docker compose ps
```

#### Step 4: Start only postgres

```bash
docker compose up -d postgres
```

Wait for it to be healthy:

```bash
docker compose ps
```

`postgres` should show `healthy`. This also re-runs `init.sql`, recreating the schema.

#### Step 5: Restore the dump

```bash
gunzip -c /backups/sentimentor/sentimentor-2026-05-04.sql.gz | \
  docker exec -i sentimentor-v2-postgres-1 \
  psql -U sentimentor -d sentimentor
```

You may see notices like `relation already exists` for indexes — this is normal and harmless. The dump includes `CREATE TABLE IF NOT EXISTS` style logic and `init.sql` already ran in Step 4.

If you see errors about duplicate tables, the cleanest approach is to drop and recreate the database before restoring:

```bash
docker exec -it sentimentor-v2-postgres-1 \
  psql -U sentimentor -c "DROP DATABASE sentimentor;" -d postgres

docker exec -it sentimentor-v2-postgres-1 \
  psql -U sentimentor -c "CREATE DATABASE sentimentor;" -d postgres

gunzip -c /backups/sentimentor/sentimentor-2026-05-04.sql.gz | \
  docker exec -i sentimentor-v2-postgres-1 \
  psql -U sentimentor -d sentimentor
```

#### Step 6: Verify the restore

```bash
docker exec -it sentimentor-v2-postgres-1 \
  psql -U sentimentor -d sentimentor -c "
    SELECT
      (SELECT COUNT(*) FROM urls) AS urls,
      (SELECT COUNT(*) FROM scrape_results) AS scrape_results,
      (SELECT COUNT(*) FROM sentiment_runs) AS sentiment_runs;
  "
```

Confirm counts are as expected for the backup date you restored from.

#### Step 7: Bring everything back up

```bash
docker compose up -d
```

Check the coordinator came up clean:

```bash
docker compose logs coordinator
curl -H "X-API-Key: <admin-key>" http://localhost:8000/status
```

The scraper and sentiment workers will resume automatically. Jobs that were `in_progress` at the time of the backup will be reclaimed after 5 minutes by the coordinator's reclaim loop.

---

## Part 4: Retention Reference

| File pattern | Example | Kept for |
|---|---|---|
| `sentimentor-YYYY-MM-DD.sql.gz` | `sentimentor-2026-05-04.sql.gz` | 7 days, then deleted |
| `sentimentor-monthly-YYYY-MM.sql.gz` | `sentimentor-monthly-2026-05.sql.gz` | Indefinitely (manual prune) |

Monthly files are never touched by the daily pruning logic — only files matching the `sentimentor-YYYY-MM-DD.sql.gz` pattern are pruned.

To manually prune monthly backups older than a year:

```bash
find /backups/sentimentor -name "sentimentor-monthly-*.sql.gz" -mtime +365 -delete
```

---

## Part 5: Future — Adding S3 or Object Storage

When you're ready to add an off-site destination (Backblaze B2, AWS S3, Cloudflare R2), the backup script needs one additional step after the rsync: upload the file with `rclone` or the `aws` CLI. The retention logic stays the same — the script pushes to epee01 and to the bucket. No changes to the systemd units are needed.

---

## Notes, Questions, and Concerns

### 1. `set -euo pipefail` and the pipe problem — fix suggested, no action needed
The backup script uses `set -euo pipefail`, which is good practice. However, the dump line pipes `docker exec pg_dump` into `gzip`:
```bash
docker exec "${CONTAINER}" pg_dump ... | gzip > "${FILEPATH}"
```
With `pipefail`, if `pg_dump` fails (e.g. container not running), the script will exit immediately and the empty/corrupt `.gz` file will be left on disk. This is actually the correct behavior — the file should not be synced or treated as valid — but it means a failed backup leaves a zero-byte file. The prune logic uses `-mtime` so it will eventually be cleaned up, but it could confuse a manual `ls`. **Suggested fix (no action required now):** add a cleanup trap to remove the partial file on exit:
```bash
trap 'rm -f "${FILEPATH}"' ERR
```
Add this line just before the dump command.

### 2. The script runs as root (via `sudo`) but the SSH key is in `~/.ssh/` — needs your attention
Step 6 runs the script with `sudo`, but the SSH key path in the script is `/home/<your-user>/.ssh/sentimentor_backup`. When systemd runs the service as root, `~` resolves to `/root`, not your home directory. **You need to decide:** either use the full absolute path in `SSH_KEY` (e.g. `/home/james/.ssh/sentimentor_backup`) — which is already what the script does — or move the key to `/root/.ssh/` and copy the public key to epee01 again from root. The absolute path approach is fine; just make sure to fill it in correctly when setting up the script.

### 3. `rsync --delete` will delete monthly backups from epee01 after they age off nalu01 — needs your attention
The rsync uses `--delete`, which mirrors the local directory to epee01 exactly. Since monthly backups accumulate indefinitely on nalu01, this is fine as long as nalu01's disk holds them. But if nalu01's disk fills up and you manually delete old monthlies locally, `--delete` will also remove them from epee01. **Decision needed:** if you want epee01 to be a true independent archive (monthlies safe even if nalu01 loses them), remove `--delete` from the rsync command and manage epee01's disk manually. If you want epee01 to always mirror nalu01 exactly, keep `--delete`.

### 4. No alert if the backup job fails silently — no action needed now, worth revisiting
If the systemd service exits non-zero (e.g. postgres container is down at 2 AM), the timer marks the run as failed in journald but nothing notifies you. You said logs are fine for now. When you're ready, `OnFailure=` in the service unit can trigger a notification unit. Worth revisiting once the system is stable.

### 5. The restore doc says `init.sql` will run on a fresh volume, which conflicts with a clean pg_dump restore — fix suggested
In the real restore (Part 3, Step 4), starting postgres on a fresh volume runs `init.sql`, which creates all the tables. Then restoring a `pg_dump` tries to create them again, causing "relation already exists" errors. The doc acknowledges this and offers the drop/recreate workaround. **Better approach:** use `pg_dump --clean` flag when dumping, which adds `DROP` statements before each `CREATE`. This makes the restore idempotent regardless of whether `init.sql` ran. Update the dump line in the script to:
```bash
docker exec "${CONTAINER}" pg_dump --clean -U "${DB_USER}" "${DB_NAME}" | gzip > "${FILEPATH}"
```
This is a safe change — `--clean` dumps are fully compatible with fresh databases too. **Suggested fix, no action needed from you.**

### 6. Hostname `epee01` must be resolvable from nalu01 — needs your attention
The rsync and SSH commands use the hostname `epee01` directly. This works if epee01 is in nalu01's `/etc/hosts` or resolvable via your local DNS/Tailscale. If not, the backup will fail with a hostname resolution error. **Verify:** `ping epee01` from nalu01. If it doesn't resolve, either add it to `/etc/hosts` or replace `epee01` in the script with its IP address or Tailscale hostname.

### 7. No monitoring of disk space on epee01 — no action needed now
Monthly backups grow indefinitely on epee01. At current database size (small — a few MB per dump), this is not a concern for a long time. Worth adding a disk space check to the script eventually, or setting up a df alert on epee01.
