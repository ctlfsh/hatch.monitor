# hatch.monitor

Sentimentor v2 scrapes the home page of every federal executive-branch `.gov` domain in the CISA
registry once a day, classifies the text for partisan content with an LLM, and publishes the
results and a live pipeline status at hatch.watch. A Postgres-backed job queue hands URLs to
Playwright scraper workers; a sentiment worker classifies each new page version in 4,000-character
chunks; a scheduler starts each daily cycle.

```
                Cloudflare (hatch.watch)
                         │
          epee01: nginx (static site + 10 s micro-cached /api/status)
                         │  Tailscale
nalu01 — docker-compose.yml
 ├─ postgres:16          job queue, scrape_results (content), scrape_observations (sightings), sentiment_runs
 ├─ coordinator          FastAPI; role-checked API keys (scraper / sentiment / admin)
 ├─ scraper-worker-1/2   GET /work → Playwright fetch in a subprocess → POST /result
 ├─ sentiment-worker     GET /sentiment-work → classify every chunk → POST /sentiment-result-batch
 └─ scheduler            daily at SCHEDULE_HOUR UTC (catches up after downtime):
                         refresh views → sync CISA URLs → start cycle → summary / alerts
```

## Quickstart

Full setup is in [`deploy.md`](deploy.md). In short (on a Mac with OrbStack, put its CLI on PATH first:
`export PATH="/Applications/OrbStack.app/Contents/MacOS/xbin:$PATH"`, and use `docker-compose` if the
`docker compose` plugin isn't registered):

```bash
cp .env.example .env                     # fill in POSTGRES_PASSWORD, keys, LLM_API_KEY
# create coordinator/keys.json with tools/generate_key.py <name> <role>
docker compose up -d postgres coordinator
docker compose --profile tools run --rm tools python tools/migrate.py
docker compose --profile tools run --rm tools python tools/sync_urls.py
docker compose up -d
```

## Common operations

| Task | Command |
|---|---|
| Pipeline status | `curl -s localhost:8000/public/status` |
| Start a cycle now | `curl -X POST -H "X-API-Key: $ADMIN_KEY" "localhost:8000/admin/start-cycle?started_by=manual"` |
| Apply schema migrations | `docker compose --profile tools run --rm tools python tools/migrate.py` |
| Refresh dashboard views | `docker compose run --rm scheduler python tools/refresh_views.py` |
| Rebuild the site's data | `docker compose run --rm scheduler python tools/build_site.py` (the scheduler does this after each cycle) |
| Fetch .gov traffic | `docker compose run --rm scheduler python tools/fetch_traffic.py` (likewise) |
| Export JSONL | `docker compose --profile tools run --rm tools python tools/export_jsonl.py --model google/gemma-4-31b-it --from 2026-12-01 --to 2026-12-31` |
| Serve the site locally (http://localhost:8080) | `docker compose --profile web up -d web` |
| Logs | `docker compose logs -f --tail 100 scraper-worker-1` |
| Backups | [`ops/backup/README.md`](ops/backup/README.md) |

## Tests

```bash
cd scraper-worker && .venv/bin/python -m pytest tests -q      # Python 3.10, as in the Playwright image
cd sentiment-worker && .venv/bin/python -m pytest tests -q    # Python 3.12
```

## Docs

| Doc | What |
|---|---|
| [`deploy.md`](deploy.md) | Install, run and operate the stack |
| [`research-dec.md`](research-dec.md) | How the system works (Dec 2026) |
| [`bugfixes-updates-dec.md`](bugfixes-updates-dec.md) | Dec 2026 fixes and the deploy runbook |
| [`external-api.md`](external-api.md), [`FRIEND_SETUP.md`](FRIEND_SETUP.md) | Running workers outside nalu01 |
| [`feature-backups.md`](feature-backups.md) | Backup design and restore procedure |
| `phase*.md`, `feature-*.md`, `bugfix-*.md` | Earlier plans and their history |
