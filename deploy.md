# Sentimentor v2 — Deployment Guide

This guide sets up a copy of the system from scratch on one machine, for development or on a new server. You should be comfortable with a terminal.

> **The live system is separate.** It runs on the Mac as `hatch-prod`, from `~/hatch/prod`, and new versions reach it only through the private `hatch.deploy` repo. To run a command from this guide on it, replace `docker compose` with `~/hatch/src/ops/deploy/compose.sh prod`. **Never use `down --volumes` or `down -v` there: it deletes the live database.** To restore a backup, see [`ops/backup/README.md`](ops/backup/README.md).

---

## Overview: What the System Is

Sentimentor v2 scrapes the homepages of ~1,300 US federal `.gov` websites, extracts their text, and runs each page through an LLM to classify it as **partisan** or **neutral** — looking for content that could be a Hatch Act violation or explicit partisan messaging.

The system runs entirely in Docker containers. Here is what each piece does:

### PostgreSQL (database)
The central store. Every URL to scrape, every scrape result, and every LLM classification lives here. No worker ever connects to the database directly — everything goes through the coordinator API. Postgres binds only to `127.0.0.1`, so it is never exposed to the network.

### Coordinator (`coordinator/`)
A FastAPI web service that is the brain of the system. It:
- Hands out scrape jobs to scraper workers (one job at a time, with domain throttling so the same domain isn't hit twice within 60 seconds)
- Accepts scrape results back from scraper workers and stores them
- Hands out batches of unclassified scrape results to the sentiment worker
- Accepts sentiment classifications back and stores them
- Reclaims stalled jobs every 60 seconds (if a worker crashes mid-job, the job counts as a failed try after 5 minutes)
- Exposes a `/status` endpoint so you can see what's happening
- All API access is authenticated with static API keys stored in `coordinator/keys.json`

### Scraper Worker (`scraper-worker/`)
A headless-browser scraper. Each instance runs a loop: ask coordinator for a URL, fetch that URL using Playwright (a real Chromium browser in stealth mode to defeat bot-detection), extract the page text, and post the result back. You can run multiple instances in parallel. Each instance is isolated in a subprocess to prevent browser crashes from taking down the worker loop.

### Sentiment Worker (`sentiment-worker/`)
Consumes scrape results and classifies them. It polls the coordinator for batches of scrape results that haven't been classified yet, sends each chunk of text to an LLM (OpenRouter by default, or a local Ollama instance), parses the JSON response, and posts the classification back to the coordinator. Long pages are split into chunks; a page is marked partisan if any chunk is partisan.

### Tools (`tools/`)
One-off administrative scripts run manually:
- `sync_urls.py` — Downloads the CISA federal domain registry CSV and seeds the `urls` table. Run this before scraping starts and periodically to catch new or removed domains.
- `gap_report.py` — Compares the CISA registry against what's in the database and reports coverage gaps.
- `generate_key.py` — Generates a cryptographically secure API key for a worker. Run this once per worker identity.
- `export_jsonl.py` — Exports classified results as JSONL for analysis.

---

## Prerequisites

Install these on the machine you're deploying to before you begin.

### Docker and Docker Compose
Docker runs all the containers. Docker Compose orchestrates them together.

- **Mac:** Install Docker Desktop from the Docker website. It includes both Docker and Compose.
- **Linux (nalu01, epee01):** Install Docker Engine and the Compose plugin:
  ```bash
  curl -fsSL https://get.docker.com | sh
  sudo usermod -aG docker $USER   # lets you run docker without sudo
  # log out and back in for the group change to take effect
  ```

Verify:
```bash
docker --version
docker compose version
```

### Git
To clone the repository.
```bash
git --version   # should already be installed
```

### An OpenRouter API key (for the sentiment worker)
The sentiment worker calls an LLM to classify pages. The default backend is OpenRouter, which provides access to many models via a single API.

1. Create an account at openrouter.ai
2. Go to Keys → Create Key
3. Save the key somewhere safe — you'll put it in `.env` shortly

If you want to use a local Ollama instance instead, see the **LLM backend options** section at the bottom.

---

## Step 1: Clone the Repository

```bash
git clone https://github.com/ctlfsh/hatch.monitor.git
cd hatch.monitor
```

All commands in this guide are run from inside the `hatch.monitor/` directory unless noted otherwise.

---

## Step 2: Create the `.env` File

The `.env` file holds secrets and configuration. It is never committed to git.

```bash
cp .env.example .env
```

Now open `.env` in a text editor. You'll fill in values as you go through the next steps. Here's what each variable means:

```
POSTGRES_PASSWORD=changeme
```
The password for the PostgreSQL database. Change this to something strong — any random string works. You don't need to remember it; Docker and the coordinator use it automatically.

```
DATABASE_URL=postgresql://sentimentor:changeme@localhost:5432/sentimentor
```
This tells the `tools/` scripts how to connect to the database directly. Change `changeme` here to match `POSTGRES_PASSWORD`. The rest stays as-is for local deployment.

```
COORDINATOR_BIND=TAILSCALE_IP
```
The host address the coordinator's port 8000 is published on. It defaults to `127.0.0.1` (this machine only). On nalu01, set it to the Tailscale IP so epee01's `/api/status` proxy can reach the coordinator.

```
HOST_UID=1000
HOST_GID=1000
```
The user the `tools` and `scheduler` containers run as, so files they write into the repo are owned by you rather than root. Set them to the output of `id -u` and `id -g`.

The remaining variables (API keys for workers and LLM config) will be filled in during Steps 3 and 5.

---

## Step 3: Generate API Keys

Every worker authenticates to the coordinator with a unique API key. You generate these with a built-in tool. The tool does not write anything to disk — it just prints a key. You will copy and paste the output into two places: `.env` and `coordinator/keys.json`.

Run the tools container once to generate each key:

```bash
docker compose --profile tools run --rm tools python tools/generate_key.py scraper-1 scraper
docker compose --profile tools run --rm tools python tools/generate_key.py scraper-2 scraper
docker compose --profile tools run --rm tools python tools/generate_key.py sentiment-1 sentiment
docker compose --profile tools run --rm tools python tools/generate_key.py admin admin
```

Each command prints output like:
```
Key for 'scraper-1' (scraper):
a3f8c2d1e4b5...

Add to coordinator/keys.json:
  "a3f8c2d1e4b5...": {"name": "scraper-1", "role": "scraper"}
```

**Important:** On the first run, Docker will build the tools image. This takes a minute. Subsequent runs are instant. The tools container starts on its own — it does not start postgres or any other service.

### 3a. Add keys to `.env`

Open `.env` and fill in the four keys you just generated:

```
SCRAPER_KEY_1=<key you generated for scraper-1>
SCRAPER_KEY_2=<key you generated for scraper-2>
SENTIMENT_KEY=<key you generated for sentiment-1>
ADMIN_KEY=<key you generated for admin>
```

The admin key is not used by any worker container. It's for calling the coordinator's admin endpoints manually (e.g. resetting failed jobs). Keep it in `.env` for reference.

### 3b. Create `coordinator/keys.json`

The coordinator reads API keys from this file — not from `.env`. They're kept separate so you can add keys for new workers later by editing this file and sending a SIGHUP, without restarting the coordinator or dropping the API. The `.env` copies are just for your reference and for passing each key to its worker container.

Create the file with the keys for all four workers. The format is a JSON object: key string → `{name, role}`. The role limits what the key may call: `scraper` (`/work`, `/result`), `sentiment` (`/sentiment-*`), `admin` (everything, including `/admin/*`). The name is also the worker's identity on the public status map, so it must match `WORKER_LOCATIONS`. The old `"key": "name"` format still loads with an inferred role and a warning in the coordinator log.

```bash
vim coordinator/keys.json
```

Paste in content like this (use your actual generated keys):

```json
{
  "a3f8c2d1e4b5...": {"name": "scraper-1",   "role": "scraper"},
  "b9e7f1c0d2a4...": {"name": "scraper-2",   "role": "scraper"},
  "c1d2e3f4a5b6...": {"name": "sentiment-1", "role": "sentiment"},
  "d4e5f6a7b8c9...": {"name": "admin",       "role": "admin"}
}
```

Save and close. The coordinator loads this file at startup and can reload it live (without restarting) if you send it a `SIGHUP` signal.

---

## Step 4: Configure the LLM (Sentiment Worker)

The sentiment worker needs to know which LLM to use. The defaults in `.env.example` use OpenRouter with `google/gemma-4-31b-it`, which is a good starting point because it's accutate and cheap. You can also use another service or a local OpenAI compatible enpoint. 

In `.env`, set your OpenRouter API key:

```
LLM_API_KEY=sk-or-v1-...your-openrouter-key...
```

The other LLM variables have sensible defaults. Leave them unless you have a reason to change them:

```
LLM_BACKEND=openrouter
LLM_MODEL=google/gemma-4-31b-it:free
LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_CHUNK_CHARS=4000        # max characters per chunk sent to LLM
LLM_MAX_RETRIES=3           # retries on LLM API failure
LLM_TIMEOUT=120             # seconds before giving up on an LLM call
SENTIMENT_BATCH_SIZE=20     # scrape results fetched per poll cycle
PROMPT_VERSION=v1           # identifies which prompt was used (stored in DB)
```

---

## Step 5: Start the Core Services

This starts Postgres and the coordinator. Do not start the workers yet — you need to seed the URL list first (Step 6).

```bash
docker compose up -d postgres coordinator
```

Docker will build the coordinator image the first time. This takes a minute or two.

Check that both services are running and healthy:

```bash
docker compose ps
```

You should see `postgres` with status `healthy` and `coordinator` with status `running`. If postgres is still starting up, wait 10-15 seconds and run `ps` again.

Check the coordinator logs to confirm it connected to the database:

```bash
docker compose logs coordinator
```

You should see a line like:
```
INFO     coordinator Keys reloaded: 4 key(s)
```

If you see an error about the keys file not found, make sure `coordinator/keys.json` exists and is valid JSON (Step 3b).

Confirm the coordinator is reachable:

```bash
curl http://localhost:8000/healthz
```

Expected response: `{"ok":true}`

Apply schema migrations. `db/init.sql` only creates the baseline schema; everything since lives in `db/migrations/`:

```bash
docker compose --profile tools run --rm tools python tools/migrate.py
```

Re-run it after every `git pull` that adds files under `db/migrations/`. `--status` lists applied and pending migrations without changing anything.

---

## Step 6: Seed the URL List

The database starts empty. You need to populate it with URLs from the CISA (Cybersecurity and Infrastructure Security Agency) federal domain registry — the official list of all `.gov` domains.

```bash
docker compose --profile tools run --rm tools python tools/sync_urls.py
```

This command:
1. Downloads the CISA CSV from GitHub (the official dotgov registry)
2. Filters to Federal Executive branch domains (the default)
3. Upserts every domain into the `domains` table
4. Inserts `https://<domain>` into the `urls` table for each domain

Expected output:
```
Fetching CISA CSV from https://...
Fetched 1342 total rows from CISA
Filtered to 487 rows ("Federal - Executive")
Domains upserted:  487
URLs inserted:     487
URLs already exist:0
All known domains seen in this CISA pull.
```

The numbers will vary — the CISA registry changes over time.

To include all domain types (not just Federal Executive), add the `--all` flag:

```bash
docker compose --profile tools run --rm tools python tools/sync_urls.py --all
```

To preview what would happen without writing to the database:

```bash
docker compose --profile tools run --rm tools python tools/sync_urls.py --dry-run
```

---

## Step 7: Verify the Database Has URLs

Before starting the workers, confirm the seed worked:

```bash
curl -H "X-API-Key: <your-admin-key>" http://localhost:8000/status
```

Replace `<your-admin-key>` with the admin key you generated in Step 3. You should see a JSON response with `urls.total` and `urls.active` both non-zero.

Example response:
```json
{
  "jobs": {"in_progress": 0},
  "urls": {"total": 1173, "active": 1173},
  "urls_awaiting": 0,
  "this_run": {"total": 0, "good": 0, "failed": 0},
  "all_time": {"total": 0, "good": 0, "failed": 0},
  "scrape_results": {"total": 0},
  "sentiment_runs": {"total": 0, "unclassified": 0},
  "sentiment_failing": 0,
  "by_worker": {},
  "last_scrape_at": null
}
```

If `urls.total` is 0, the seed failed or the tools container is connecting to the wrong database. Check that `DATABASE_URL` in `.env` matches your `POSTGRES_PASSWORD`.

---

## Step 8: Start the Workers

Now start the scraper workers, the sentiment worker, and the scheduler:

```bash
docker compose up -d scraper-worker-1 scraper-worker-2 sentiment-worker scheduler
```

This builds the scraper-worker and sentiment-worker images (takes several minutes the first time — the scraper image is large because it includes a full Chromium browser).

Watch the logs to confirm they start successfully:

```bash
docker compose logs -f scraper-worker-1
```

You should see lines like:
```
2026-05-03 12:00:01 INFO [nalu01-scraper-1] Starting. coordinator=http://coordinator:8000 worker_id=nalu01-scraper-1
2026-05-03 12:00:03 INFO [nalu01-scraper-1] GET /work → job_id=1 url=https://dhs.gov
```

If you see `401 Unauthorized`, the `SCRAPER_KEY_1` in `.env` does not match a key in `coordinator/keys.json`. Double-check both.

If you see `No work available. Backoff 5s` immediately, the URL seed didn't complete or the coordinator hasn't picked up URLs yet. Check `/status` again.

Check the sentiment worker:

```bash
docker compose logs -f sentiment-worker
```

It will log `No work available` at first — that's normal. The sentiment worker has nothing to classify until the scraper workers start producing results. It will start picking up work automatically once scrape results exist.

---

## Step 9: Monitor Progress

### Quick status check
```bash
curl -H "X-API-Key: <your-admin-key>" http://localhost:8000/status
```

During a cycle, `urls_awaiting` counts down to 0 and `this_run.good` / `this_run.failed` grow (one per URL: a URL that succeeds on a retry counts as good). `sentiment_runs.unclassified` is how many scrape results the sentiment worker still has to process for the configured model; `sentiment_failing` is how many are waiting out a failure cooldown. Results are cached for `STATUS_CACHE_SECONDS` (10 s).

### Follow all logs at once
```bash
docker compose logs -f
```

### Check container health
```bash
docker compose ps
```

All containers should show `running`. If any show `exited`, check their logs:
```bash
docker compose logs <service-name>
```

### Query the database

Drop into an interactive psql session:
```bash
docker compose exec postgres psql -U sentimentor -d sentimentor
```

Useful queries:
```sql
-- overall counts
SELECT (SELECT COUNT(*) FROM urls) AS urls,
       (SELECT COUNT(*) FROM scrape_results) AS scrapes,
       (SELECT COUNT(*) FROM sentiment_runs) AS classifications;

-- partisan sites found so far
SELECT url, score, partisan_quote FROM mv_latest_sentiment WHERE label = 'partisan';

-- latest results by score
SELECT url, label, score, rationale FROM mv_latest_sentiment ORDER BY score DESC LIMIT 20;
```

Type `\q` to exit psql.

**Note:** `mv_latest_sentiment` is a materialized view — it does not update automatically as new scrapes come in. Refresh it manually before querying to get current results:
```bash
docker compose exec postgres psql -U sentimentor -d sentimentor -c "REFRESH MATERIALIZED VIEW mv_latest_sentiment;"
```

---

## Step 10: Routine Operations

### Restart a single worker
```bash
docker compose restart scraper-worker-1
```

### Stop everything
```bash
docker compose down
```

This stops and removes containers but keeps the database volume intact. All data is preserved.

### Re-seed URLs (run periodically to catch registry changes)
```bash
docker compose --profile tools run --rm tools python tools/sync_urls.py
```

The sync is safe to run at any time while the system is running. Domains are upserted (updated if changed, inserted if new). Existing URLs get their `organization` and `domain_type` refreshed from CISA, but `active` is never touched, so URLs you deactivated by hand stay deactivated.

### Add a new API key without restarting the coordinator
1. Generate the key: `docker compose --profile tools run --rm tools python tools/generate_key.py <name> <role>`
2. Add it to `coordinator/keys.json`
3. Reload the keys — either via SIGHUP (instant, no HTTP needed):
   ```bash
   docker compose exec coordinator kill -HUP 1
   ```
   Or via the admin API (useful when calling remotely):
   ```bash
   curl -X POST -H "X-API-Key: <admin-key>" http://localhost:8000/admin/reload-keys
   ```

The SIGHUP approach works because the coordinator registers a `signal.signal(SIGHUP, reload_keys)` handler at startup — PID 1 inside the container is the uvicorn process. The file is re-read immediately with no downtime.

### Start a scrape cycle by hand
The scheduler starts one cycle a day at `SCHEDULE_HOUR` UTC (and catches up after downtime). To start one now:
```bash
curl -X POST -H "X-API-Key: <admin-key>" "http://localhost:8000/admin/start-cycle?started_by=manual"
```
Add `&limit=N` to activate only N URLs. Within `MIN_CYCLE_GAP_HOURS` (default 6) of the last cycle it answers 409 unless you add `&force=true`: cycles close together can get our address blocked. Watch progress with `curl -s localhost:8000/public/status`: `urls_awaiting` counts down to 0 as the cycle finishes. Each URL gets up to `MAX_SCRAPE_ATTEMPTS` tries per cycle; a site that also refused us (403 etc.) last time gets one, and one blocked for over a week is only tried weekly; jobs stuck longer than `JOB_TIMEOUT_SECONDS` are reclaimed automatically.

### Sentiment failures
Each scrape is classified all-or-nothing: either every chunk is stored or nothing is. When a request fails, the worker sends the model a tiny one. If that fails too, the server is down: the worker waits and blames no scrape. If it works, the scrape is the problem (a refusal, timeouts or an unreadable reply): it is recorded in `sentiment_failures`, retried up to `MAX_SENTIMENT_ATTEMPTS` times, then retried again 24 h after its last attempt. `sentiment_failing` in `/public/status` counts the ones waiting out that cooldown. To see why:
```bash
docker compose exec postgres psql -U sentimentor -d sentimentor -c "SELECT scrape_result_id, attempts, last_error FROM sentiment_failures ORDER BY last_attempt_at DESC LIMIT 20;"
```
To retry them all now (e.g. after fixing `LLM_MODEL`): `DELETE FROM sentiment_failures;`

### Repair legacy sentiment rows (once, when upgrading past migration 003)
Migration 004 refuses to run while old `sentiment_runs` rows lack `chunk_count`. Backfill complete sets and delete incomplete ones (they are reclassified automatically), then migrate again:
```bash
docker compose --profile tools run --rm tools python tools/repair_sentiment.py --dry-run
docker compose --profile tools run --rm tools python tools/repair_sentiment.py
docker compose --profile tools run --rm tools python tools/migrate.py
```

### Turn on the slogan list

With `SLOGANS_VERSION=s1`, campaign slogans are found with a fixed list as well as by the model, and labels are stored
under a version ending in `+s1`. Earlier labels are copied to that version without asking the model, so every day on the
site is counted the same way. Do this between scrape cycles:

```bash
docker compose stop sentiment-worker
docker compose exec scheduler python tools/apply_slogans.py v3+think+x5 --dry-run
docker compose exec scheduler python tools/apply_slogans.py v3+think+x5
# set SLOGANS_VERSION=s1 in .env, then:
docker compose up -d coordinator sentiment-worker
docker compose exec scheduler python tools/refresh_views.py
docker compose exec scheduler python tools/build_site.py
```

To go back, set `SLOGANS_VERSION=off`, delete the rows whose `prompt_version` ends in `+s1` and repeat the last two steps.
The old labels are still there.

### Run the gap report
Shows which CISA domains are missing from your database and which DB domains are no longer in the CISA registry:
```bash
docker compose --profile tools run --rm tools python tools/gap_report.py
```

---

## Troubleshooting

### Coordinator can't connect to Postgres
- Check that Postgres is healthy: `docker compose ps`
- Check Postgres logs: `docker compose logs postgres`
- The coordinator uses the Docker internal hostname `postgres` — this works automatically inside Docker Compose. The `DATABASE_URL` in the coordinator container is set by `docker-compose.yml` and does not use the `.env` value for `DATABASE_URL` (that one is only for the tools scripts).

### Worker gets 401 Unauthorized
- The key in `.env` doesn't match any key in `coordinator/keys.json`
- Check `coordinator/keys.json` is valid JSON: `cat coordinator/keys.json | python3 -m json.tool`
- Check that the coordinator loaded the keys: `docker compose logs coordinator | grep "Keys reloaded"`

### Scraper workers produce no results
- Check the worker logs for specific errors
- Some `.gov` sites block scrapers even with stealth mode — errors are stored as scrape results with `status_code=0` and an error message
- The worker uses exponential backoff: if it can't reach the coordinator it waits 5s, then 10s, then 20s, up to 60s

### Sentiment worker logs `LLM error after N attempts`
- Your `LLM_API_KEY` is wrong or has no credits
- OpenRouter may be rate-limiting you — the worker backs off automatically and retries
- Test your API key manually:
  ```bash
  curl https://openrouter.ai/api/v1/models \
    -H "Authorization: Bearer <your-key>"
  ```

### `relation "jobs" does not exist` / schema not initialized
Postgres only runs `init.sql` on a **fresh, empty volume**. If the volume already existed (even from a failed first start), the schema is never created and every coordinator query fails with `UndefinedTableError`.

If the database is empty, load the schema by hand, then run the migrations (Step 5):
```bash
docker compose exec -T postgres psql -U sentimentor -d sentimentor -v ON_ERROR_STOP=1 < db/init.sql
```

Otherwise, confirm `init.sql` ran:
```bash
docker compose logs postgres | grep -i "init\|error"
```
You should see `running /docker-entrypoint-initdb.d/init.sql` with no ERROR line.

### `.env` values with inline comments break workers
Inline comments after values are not valid in dotenv files — Docker passes the full string including the comment as the variable value, causing parse errors like:
```
ValueError: invalid literal for int() with base 10: '3000   # ms to wait...'
```
Keep `.env` values clean with no trailing `#` comments. Comments go on their own line above the value.

### `mv_latest_sentiment` returns 0 rows
The materialized views only reflect data from when they were last refreshed. The scheduler refreshes both at the start of each daily run. To refresh them now:
```bash
docker compose run --rm scheduler python tools/refresh_views.py
```

---

## LLM Backend Options

### OpenRouter (default)
Uses hosted models. Costs money per token. Reliable and fast. Set `LLM_BACKEND=openrouter` and `LLM_API_KEY=<your key>`.

Change the model by setting `LLM_MODEL` to any model slug from openrouter.ai/models. Examples:
- `google/gemma-4-31b-it:free` (default — free tier, good quality)
- `google/gemma-4-31b-it` (paid, same model without rate limits)
- `anthropic/claude-haiku-4-5` (fast and cheap)
- `meta-llama/llama-3.1-8b-instruct`

### Local Ollama (george or any Ollama host)
Set these in `.env`:
```
LLM_BACKEND=ollama
LLM_MODEL=llama3.1:8b          # or whatever model you have pulled
LLM_API_KEY=                   # leave empty — Ollama doesn't require auth
LLM_BASE_URL=http://<host>:11434/v1   # replace <host> with the Ollama machine's IP
```

Ollama must be running and have the model pulled on the target machine. Test connectivity:
```bash
curl http://<host>:11434/v1/models
```

---

## Moving to Production (nalu01)

Once everything works locally, deploying to nalu01 is straightforward:

1. `git clone` the repo on nalu01 (same as Step 1)
2. Copy your local `.env` and `coordinator/keys.json` to nalu01 (or recreate them)
3. Run all the same steps above
4. `docker compose up -d` starts everything

The `docker-compose.yml` already has `restart: unless-stopped` on all services, so they survive reboots automatically.

For remote scraper workers on epee01, use `docker-compose.worker.yml`:
```bash
# on epee01
COORDINATOR_URL=<coordinator URL> API_KEY=<scraper key> WORKER_ID=epee01-scraper-1 \
  docker compose -f docker-compose.worker.yml up -d
```

The worker compose file pulls the pre-built image from `ghcr.io/ctlfsh/sentimentor-scraper-worker:latest` — no build step needed on remote nodes.
