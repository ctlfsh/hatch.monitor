# Plan: URL Registry Tooling (v2)
**Date:** 2026-04-14

---

## Context

This plan is scoped to the URL registry tooling within the v2 microservices system. The full v2 architecture is documented in `overview.md` — it uses PostgreSQL, FastAPI coordinators, stateless Playwright scraper workers, and Docker Compose.

**v2 is a clean-slate implementation.** v1 data stays in v1. There is no migration of historical scrape data into v2.

This document covers two supporting tools that live in `v2/tools/`:

1. **`sync_urls.py`** — fetch the CISA federal domain registry and upsert into the v2 Postgres `domains` and `urls` tables
2. **`gap_report.py`** — compare the CISA registry against the `urls` table and report coverage gaps

These tools are setup and maintenance utilities, not part of the recurring production workflow. Once URLs are seeded, the v2 scraper/coordinator/sentiment workers take over.

---

## Target database: v2 Postgres schema

The v2 schema is defined in `db/init.sql`. Relevant tables:

```
domains(domain PK, organization, city, state, domain_type, security_contact, agency, first_seen_at, last_seen_at)
urls(id PK, domain FK, url, scrape_interval_hours DEFAULT 24, active, organization, domain_type, notes, created_at, updated_at)
scrape_results(id PK, url_id FK, scraped_at, status_code, title, text, word_count, text_hash, error)
sentiment_runs(id PK, scrape_result_id FK, model, prompt_version, label, score, rationale, partisan_quote, label_override DEFAULT false, created_at)
jobs(id PK, url_id FK, job_type, status, claimed_by, created_at, claimed_at, completed_at, error)
```

### Schema notes for `db/init.sql`

Write from scratch with all of the following baked in (pre-launch system, no migration scripts needed).

**`domains` table:**
```sql
first_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now()  -- when this domain first appeared in CISA
last_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now()  -- updated every sync run; stale = deregistered
```

**`urls` table:**
```sql
organization          TEXT,     -- from CISA: 'Department of Commerce'
domain_type           TEXT,     -- from CISA: 'Federal - Executive'
notes                 TEXT,     -- manual annotations: 'archive', 'alias', etc.
scrape_interval_hours INTEGER NOT NULL DEFAULT 24  -- daily monitoring
```

**`sentiment_runs` table:**
```sql
partisan_quote  TEXT,                              -- exact quote used as partisan evidence
label_override  BOOLEAN NOT NULL DEFAULT false     -- true when label was manually overridden
```

**`sentiment_runs` unique constraint:**
```sql
UNIQUE(scrape_result_id, model, prompt_version)    -- allows re-classification when prompt changes
```

**Materialized views** must use `DATE(scraped_at)` for date grouping in `mv_partisan_over_time`.

---

## Data source: CISA dotgov-data

- URL: `https://raw.githubusercontent.com/cisagov/dotgov-data/main/current-federal.csv`
- Updated: daily by CISA
- Fields: `domain, domain_type, organization, suborganization, city, state, security_contact`
- Coverage: ~1,341 total federal domains (1,195 Federal - Executive, 120 Legislative, 24 Judicial)
- Scope decision: **default to Federal - Executive only** for scraping; other types can be opted in

**Why CISA and not GSA Federal Website Index:**
- GSA includes subdomains (tens of thousands of URLs) — too broad for homepage monitoring
- CISA is the authoritative registry of domain *ownership* — it's the right source for "which agencies exist"
- CISA updates daily, so new domains like `trumpgoldcard.gov` appear as soon as registered

---

## Gap analysis (v1 corpus vs CISA, as of 2026-04-14)

Included here as reference for which domains to prioritize activating in v2 — not as an import guide.

| Category | Count |
|---|---|
| CISA Federal - Executive domains | 1,195 |
| Domains in v1 corpus but not in CISA | 31 (likely deregistered) |
| CISA exec domains never scraped in v1 | **35** |

**35 domains new to v2 — high priority:**

| Domain | Organization | Priority |
|---|---|---|
| `trumpgoldcard.gov` | Commerce | High — direct Trump branding |
| `trumpaccounts.gov` | Treasury | High — direct Trump branding |
| `saveamerica.gov` | EOP | High — campaign-style name |
| `alien.gov` / `aliens.gov` | EOP | High — immigration messaging |
| `freedom.gov` | EOP | High |
| `sotu.gov` | EOP | High — State of the Union |
| `greathealthcare.gov` / `realfood.gov` / `onlyfarms.gov` | EOP | Medium |
| `aicenter.gov` / `aiexports.gov` | Commerce | Medium |
| `screwworm.gov` | Agriculture | Medium |
| `fosteringthefuture.gov` / `fosteringthefuturetogether.gov` | EOP | Medium |
| `techforce.gov` / `techcorps.gov` | EOP/Peace Corps | Medium |
| `bebest.gov` | EOP | Review (prior admin initiative) |
| `merrychristmas.gov` / `250.gov` | EOP | Review (may be placeholders) |

---

## Tool 1: `sync_urls.py`

**Purpose:** Fetch the CISA federal domain CSV and upsert into the v2 Postgres `domains` and `urls` tables. Safe to re-run — idempotent via INSERT ON CONFLICT.

**Location:** `v2/tools/sync_urls.py`

**Usage:**
```
python tools/sync_urls.py
python tools/sync_urls.py --domain-type "Federal - Executive"   # default
python tools/sync_urls.py --all                                  # all CISA categories
python tools/sync_urls.py --dry-run                              # print without writing
```

**Logic:**
```
1. Load DATABASE_URL via python-dotenv from v2/.env

2. Fetch CISA CSV:
   GET https://raw.githubusercontent.com/cisagov/dotgov-data/main/current-federal.csv
   Parse with csv.DictReader
   Record run_start = now()

   Validate the response:
   - HTTP status != 200 → abort with error: "CISA fetch failed (HTTP {status}) — sync aborted, no DB changes made"
   - Row count < 1000 → abort with error: "CISA returned only {n} rows — suspiciously low, possible data issue, sync aborted"
   - Last-Modified header more than 7 days old → warn: "WARNING: CISA CSV last modified {date} — data may be stale"
   These checks guard against the upstream repo going away or going stale without silently poisoning the DB.

3. For each row (filtered by --domain-type unless --all):
   a. Upsert into domains:
      INSERT INTO domains(domain, organization, city, state, domain_type, security_contact, first_seen_at, last_seen_at)
      VALUES (..., now(), now())
      ON CONFLICT(domain) DO UPDATE SET
        organization  = EXCLUDED.organization,
        domain_type   = EXCLUDED.domain_type,
        last_seen_at  = now()
        -- first_seen_at never overwritten — preserves original registration date
        -- notes never overwritten — only set manually

   b. Upsert into urls:
      INSERT INTO urls(domain, url, scrape_interval_hours, active, organization, domain_type)
      VALUES (domain, 'https://' || domain, 24, true, organization, domain_type)
      ON CONFLICT(url) DO NOTHING
      -- don't overwrite active/interval settings the operator has customized

4. Print summary:
   - N domains upserted, M urls inserted (new), K urls already exist
   - X domains not seen this run (last_seen_at < run_start — possible deregistrations)
```

**Key decisions:**
- `ON CONFLICT DO NOTHING` on `urls` — preserves operator customizations (active flag, custom interval)
- `notes` column never touched by sync — only set manually
- `first_seen_at` set once on insert, never overwritten — records when a domain first appeared in CISA
- `last_seen_at` updated to `now()` on every sync — domains absent from the current CISA pull will have a stale value, making deregistrations queryable (`WHERE last_seen_at < :run_start`)
- `DATABASE_URL` loaded via `python-dotenv` from the shared `v2/.env` — same file used by coordinator and workers

---

## Tool 2: `gap_report.py`

**Purpose:** Compare the live CISA federal domain list against what's in the v2 `urls`/`scrape_results` tables and report coverage gaps.

**Location:** `v2/tools/gap_report.py`

**Usage:**
```
python tools/gap_report.py
python tools/gap_report.py --domain-type "Federal - Executive"
python tools/gap_report.py --never-scraped          # show only domains with no scrape_results
```

**Output:**
```
CISA Federal - Executive domains:     1,195
In urls table:                        1,160
Never scraped (no scrape_results):       35
In urls table, not in CISA:             31  (likely deregistered, last_seen_at stale)

Missing from CISA exec (never scraped):
  trumpgoldcard.gov    Department of Commerce
  trumpaccounts.gov    Department of the Treasury
  ...

In urls table, not in current CISA:
  consumerfinancialbureau.gov    last_seen_at: 2025-10-01
  ...
```

**Key decisions:**
- Fetches CISA CSV live at runtime — report reflects today's CISA list
- "Not in CISA" detected via `last_seen_at` staleness in the DB, not a set diff (avoids a second CSV fetch)

---

## Relationship to v2 production workflow

Once URLs are seeded via `sync_urls.py`:

- The **coordinator** (`coordinator/main.py`) handles job dispatch via `SELECT FOR UPDATE SKIP LOCKED`
- **Scraper workers** poll for jobs, scrape, write to `scrape_results`
- **Sentiment workers** poll for unclassified `scrape_results`, write to `sentiment_runs`
- The **materialized views** `mv_latest_sentiment` and `mv_partisan_over_time` power the frontend

`sync_urls.py` is run periodically (e.g., weekly via cron) to pick up newly registered CISA domains. `gap_report.py` is on-demand for human review.

---

## Todo list

### Phase 1: Project structure

- [x] **1a** — Create directory `v2/db/`
- [x] **1b** — Create directory `v2/tools/`
- [x] **1c** — Create `v2/.env.example` with `DATABASE_URL=postgresql://user:pass@localhost:5432/sentimentor`

### Phase 2: Schema (`db/init.sql`)

- [x] **2a** — Create `v2/db/init.sql` with `domains` table
- [x] **2b** — Add `urls` table to `init.sql`
- [x] **2c** — Add `scrape_results` table to `init.sql`
- [x] **2d** — Add `sentiment_runs` table to `init.sql`
- [x] **2e** — Add `jobs` table to `init.sql`
- [x] **2f** — Add materialized view `mv_latest_sentiment`: most recent `sentiment_runs` row per URL
- [x] **2g** — Add materialized view `mv_partisan_over_time`: partisan count grouped by `DATE(scraped_at)`
- [ ] **2h** — Verify schema compiles cleanly against a local Postgres instance: `psql -f db/init.sql` *(pending — run when DB container is available)*

### Phase 3: `sync_urls.py`

- [x] **3a** — Create `v2/tools/sync_urls.py` with `argparse`: `--domain-type` (default `"Federal - Executive"`), `--all`, `--dry-run`
- [x] **3b** — Load `DATABASE_URL` via `python-dotenv` from `v2/.env`
- [x] **3c** — Implement CISA CSV fetch with validation:
  - Abort on HTTP status != 200
  - Abort if row count < 1000
  - Warn if `Last-Modified` header is more than 7 days old
- [x] **3d** — Implement domain filter: skip rows not matching `--domain-type` unless `--all`
- [x] **3e** — Implement `domains` upsert:
  - `INSERT ... ON CONFLICT(domain) DO UPDATE SET organization, domain_type, last_seen_at = now()`
  - Never overwrite `first_seen_at` or `notes`
- [x] **3f** — Implement `urls` upsert:
  - `INSERT ... ON CONFLICT(url) DO NOTHING`
  - URL format: `https://` + domain (no trailing slash)
- [x] **3g** — Implement `--dry-run`: print all planned inserts/updates without writing to DB
- [x] **3h** — Implement summary output:
  - Domains upserted, URLs inserted (new), URLs already existing
  - Count of domains not seen this run (`last_seen_at < run_start`)
- [ ] **3i** — Test: run `--dry-run` first, then live against local Postgres *(pending — run when DB container is available)*
- [ ] **3j** — Test: verify `domains` row count ~1,195 (Federal - Executive) and `urls` row count matches *(pending — run when DB container is available)*

### Phase 4: `gap_report.py`

- [x] **4a** — Create `v2/tools/gap_report.py` with `argparse`: `--domain-type` (default `"Federal - Executive"`), `--never-scraped`
- [x] **4b** — Load `DATABASE_URL` via `python-dotenv` from `v2/.env`
- [x] **4c** — Fetch CISA CSV live (same fetch + validation logic as `sync_urls.py`)
- [x] **4d** — Query `urls` table for all known domains
- [x] **4e** — Compute and print summary counts:
  - CISA domains (filtered by type)
  - In `urls` table
  - Never scraped (no `scrape_results` rows)
  - In `urls` table but not in current CISA (detected via stale `last_seen_at`)
- [x] **4f** — Print detail lists: missing CISA domains, stale/not-in-CISA domains with `last_seen_at`
- [x] **4g** — Implement `--never-scraped` filter: show only domains with zero `scrape_results`
- [ ] **4h** — Test: run after `sync_urls.py`, verify counts look reasonable *(pending — run when DB container is available)*

### Phase 5: Activate domains for scraping

- [ ] **5a** — Run `gap_report.py` and review the 35 priority domains listed in the gap analysis above *(pending — requires DB + sync_urls.py run)*
- [ ] **5b** — For each domain, decide: activate, skip, or flag for review *(operator action)*
- [ ] **5c** — Run `UPDATE urls SET active=true WHERE domain IN (...)` for approved domains *(operator action)*
- [ ] **5d** — Verify activated domains appear in the coordinator's pending-jobs queue *(operator action)*

---

## Resolved decisions

**Q1: `db/init.sql` delivery — ALTER or full rewrite?**
**Resolved:** Write `db/init.sql` from scratch. No migration scripts. Pre-launch system with no production data.

**Q2: v1 historical data — import or leave standalone?**
**Resolved:** v2 is a clean-slate implementation. v1 data stays in v1. No import tool, no backward compatibility. The gap analysis table above is kept as reference for domain prioritization only.

**Q3: `DATABASE_URL` environment for tool runs?**
**Resolved:** Tools load `DATABASE_URL` via `python-dotenv` from the shared `v2/.env` — the same file used by the coordinator and workers. No separate `.env` in `v2/tools/`.

**Q4: `gap_report.py` — live CISA fetch or DB comparison?**
**Resolved:** Fetches CISA CSV live for the domain list; detects "not in CISA" via `last_seen_at` staleness in the DB rather than a second pass. This avoids drift between a sync run and a report run for the deregistration case.

**Q5: `first_seen_at`/`last_seen_at` — separate history table or columns on `domains`?**
**Resolved:** Columns on `domains`. Sufficient for querying new registrations (`first_seen_at >= ...`), deregistrations (`last_seen_at < last_sync`), and timeline visualization. A full event log would be needed only if domains can be deregistered and re-registered — unlikely for .gov.

---

## Open questions

**Q6: Should `sync_urls.py` automatically set `urls.active=false` when a domain's `last_seen_at` goes stale?**
**Resolved:** No — leave stale domains active and keep scraping them. The harm is minimal (a few extra jobs, likely 4xx results) and the upside is real: scrape history for a domain that disappears from CISA tells you *when* it went offline, which is different from when it was deregistered. The gap report surfaces stale domains for manual review if needed. This also provides resilience if the CISA data source goes stale or the upstream repo disappears — existing domains continue to be monitored uninterrupted.
