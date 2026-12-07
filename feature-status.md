# Feature: Live Status Dashboard

## Goal

Display live system status on the hatch.watch website — job queue progress, worker activity, per-worker scrape counts, and a map showing where each worker node is located — updating automatically without a full page reload.

---

## Architecture decided

```
Browser (local network)
    ↓  fetch /api/status every 15s
nginx on epee01 (hatch.watch)
    ├── /               → static index.html
    └── /api/status     → proxy_pass http://100.99.91.99:8000/public/status  [Tailscale, no auth]

coordinator on nalu01 (port 8000, Tailscale-accessible)
    └── GET /public/status  → new unauthenticated read-only endpoint
```

Key decisions:
- **No cloudflared tunnel required for this feature.** epee01 and nalu01 are on the same Tailscale network. nginx proxies directly over Tailscale. No internet exposure.
- **Polling, not WebSockets or SSE.** The page fetches `/api/status` on a 15-second interval via `setInterval` + `fetch`. Status data changes on the order of minutes; polling is sufficient and far simpler.
- **New unauthenticated `/public/status` endpoint** on the coordinator. Returns only safe aggregate counts plus per-worker job counts and location metadata. The existing `/status` endpoint (auth required, full data) is unchanged.
- **nginx acts as the only bridge** between epee01 and nalu01. The browser never makes cross-origin requests; it hits its own origin (`hatch.watch/api/status`) and nginx proxies transparently.
- **Worker locations stored in `.env`** as a JSON blob keyed by WORKER_ID. Coordinates are city-level (obfuscated) — precise enough to distinguish two locations on a map, not precise enough to identify a building. The coordinator reads this at startup and merges it into the public status response.

---

## Coordinator port binding

The coordinator's docker-compose.yml currently binds to `127.0.0.1:8000`. To let epee01 reach nalu01's coordinator, bind to nalu01's Tailscale IP:

```yaml
ports:
  - "100.99.91.99:8000:8000"   # nalu01 Tailscale IP
```

Tailscale IPs are permanent for the device — they never change regardless of router config or DHCP lease renewals. The binding is unambiguous (Tailscale has its own `tailscale0` interface, distinct from the LAN interface). This value is a literal in `docker-compose.yml` — it's not a secret and doesn't belong in `.env`.

The cloudflared tunnel (when set up later for external API access) connects to `localhost:8000` from inside nalu01 and is unaffected by this change.

---

## Worker location data

### Design

Each worker has a `WORKER_ID` (e.g. `nalu01-scraper-1`). Location is stored as city-level lat/lon — precise enough to distinguish two locations on a map, not precise enough to identify a building.

### Coordinates

| Worker | Location | Lat | Lon |
|---|---|---|---|
| nalu01-scraper-1 | Makakilo | 21.3626 | -158.0848 |
| nalu01-scraper-2 | Kapolei | 21.3364 | -158.0654 |

Both scrapers run on the same machine (nalu01). During testing only one will be active at a time, so overlapping markers on the map are not a concern. If both are running simultaneously, Leaflet will render them on top of each other — the tooltip still works, which is acceptable.

### Storage: `.env` on nalu01

Add a `WORKER_LOCATIONS` variable to the `.env` file. Value is a JSON object mapping WORKER_ID to `{lat, lon, label}`:

```bash
WORKER_LOCATIONS='{"nalu01-scraper-1": {"lat": 21.3626, "lon": -158.0848, "label": "Makakilo"}, "nalu01-scraper-2": {"lat": 21.3364, "lon": -158.0654, "label": "Kapolei"}}'
```

Notes:
- `label` is the display name shown on the map tooltip and worker list — use the neighborhood/city name, not the host name.
- Workers without a matching entry in `WORKER_LOCATIONS` still appear in the status table but without map markers.
- External workers (friends' machines) can be added here too once you know their approximate location.
- The `.env` file is gitignored so these coordinates don't end up in version control.

### Passing to the coordinator container

In `docker-compose.yml`, add `WORKER_LOCATIONS` to the coordinator's environment block:

```yaml
coordinator:
  build: ./coordinator
  restart: unless-stopped
  environment:
    DATABASE_URL: postgresql://sentimentor:${POSTGRES_PASSWORD}@postgres:5432/sentimentor
    KEYS_FILE: /app/keys.json
    WORKER_LOCATIONS: ${WORKER_LOCATIONS:-{}}
```

The `:-{}` default means if the variable is absent the coordinator gets an empty JSON object and simply shows no map markers.

---

## Implementation — five parts

### Part 1: Add `GET /public/status` to the coordinator

**`coordinator/main.py`** — add at module level after the existing imports, parse the location env var once at startup:

```python
import json as _json

_worker_locations: dict = _json.loads(os.environ.get("WORKER_LOCATIONS", "{}"))
```

Add the endpoint after the existing `healthz` endpoint:

```python
@app.get("/public/status")
async def get_public_status():
    status = await db.get_status(app.state.pool)
    by_worker = status["by_worker"]  # {worker_id: completed_count}

    workers = []
    for worker_id, completed in by_worker.items():
        entry = {
            "id": worker_id,
            "completed": completed,
        }
        loc = _worker_locations.get(worker_id)
        if loc:
            entry["lat"] = loc["lat"]
            entry["lon"] = loc["lon"]
            entry["label"] = loc.get("label", worker_id)
        workers.append(entry)

    return {
        "jobs": status["jobs"],
        "scrape_results": status["scrape_results"],
        "sentiment_runs": status["sentiment_runs"],
        "workers": workers,
    }
```

What this exposes:
- `jobs`: `{pending, in_progress, completed, failed}` counts
- `scrape_results`: `{total}` count
- `sentiment_runs`: `{total, unclassified}` counts
- `workers`: array of worker objects, each with `id`, `completed` (job count), and optionally `lat`, `lon`, `label` if location is configured

What this does NOT expose: individual URLs, scraped text, API keys, rationale text, partisan quotes, exact addresses, or anything from the domains table.

No changes to `coordinator/db.py` are needed — `get_status()` already returns `by_worker`.

**Verify locally after deploying:**
```bash
curl http://localhost:8000/public/status
```

Expected response shape:
```json
{
  "jobs": {"pending": 200, "in_progress": 2, "completed": 480, "failed": 0},
  "scrape_results": {"total": 480},
  "sentiment_runs": {"total": 412, "unclassified": 68},
  "workers": [
    {"id": "nalu01-scraper-1", "completed": 240, "lat": 21.3626, "lon": -158.0848, "label": "Makakilo"},
    {"id": "nalu01-scraper-2", "completed": 240, "lat": 21.3364, "lon": -158.0654, "label": "Kapolei"}
  ]
}
```

---

### Part 2: Change the coordinator port binding on nalu01

In `docker-compose.yml`, change the coordinator ports line:

```yaml
# Before
ports:
  - "127.0.0.1:8000:8000"

# After — bind to nalu01's Tailscale IP
ports:
  - "100.99.91.99:8000:8000"
```

Apply the change:
```bash
docker compose up -d coordinator
```

Verify epee01 can reach it (run from epee01):
```bash
curl http://100.99.91.99:8000/public/status
```

Should return the JSON above. The auth-protected endpoints (`/work`, `/status`, `/admin/*`) still require a valid `X-API-Key` header — the port change does not affect that.

---

### Part 3: Add the nginx proxy block on epee01

epee01 currently runs nginx via a single `docker run` command:

```bash
docker run -d --name sentimentor-web \
  --restart unless-stopped \
  -v /home/wikiwiki/wrangling/sentimentor-web/site:/usr/share/nginx/html:ro \
  -p 127.0.0.1:8080:80 \
  nginx:alpine
```

Key facts:
- Image is `nginx:alpine`
- Site files live at `/home/wikiwiki/wrangling/sentimentor-web/site` on epee01, mounted to `/usr/share/nginx/html` in the container
- Bound to `127.0.0.1:8080` — something upstream (cloudflared or another proxy on epee01) handles the public 80/443 and forwards to 8080
- nginx config is the stock default — no customization yet

**Convert to docker-compose and add the proxy config in one step.**

Create `/home/wikiwiki/wrangling/sentimentor-web/docker-compose.yml` on epee01:

```yaml
services:
  nginx:
    image: nginx:alpine
    restart: unless-stopped
    volumes:
      - /home/wikiwiki/wrangling/sentimentor-web/site:/usr/share/nginx/html:ro
      - /home/wikiwiki/wrangling/sentimentor-web/nginx.conf:/etc/nginx/conf.d/default.conf:ro
    ports:
      - "127.0.0.1:8080:80"
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
```

Create `/home/wikiwiki/wrangling/sentimentor-web/nginx.conf` on epee01:

```nginx
server {
    listen 80;
    server_name hatch.watch;

    root /usr/share/nginx/html;
    index index.html;

    location / {
        try_files $uri $uri/ /index.html;
    }

    # status proxy — forwards to coordinator's public endpoint on nalu01 via Tailscale
    location /api/status {
        proxy_pass http://100.99.91.99:8000/public/status;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

`nginx:alpine`'s default config includes `/etc/nginx/conf.d/default.conf` as the stock server block. Mounting your own file at that path replaces it cleanly without touching the image.

**Stop the existing container and bring up the compose service:**

```bash
docker stop sentimentor-web && docker rm sentimentor-web
cd /home/wikiwiki/wrangling/sentimentor-web
docker compose up -d
```

Verify nginx is running and the proxy works:
```bash
curl http://localhost:8080/api/status
```

---

### Part 4: Map library choice

Use **Leaflet.js** with **OpenStreetMap** tiles — free, open source, no API key required. Load from CDN:

```html
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
```

The map initializes once on page load centered on the Ewa/Kapolei area of Oahu. Each worker with lat/lon gets a circle marker. On each 15-second poll, markers are updated in place — no full map reinitialize, just update tooltips as needed.

---

### Part 5: Add status display to index.html

**HTML — add a status section wherever appropriate in index.html:**

```html
<section id="system-status">
  <h2>System Status</h2>

  <div id="status-grid">
    <div class="stat">
      <span class="label">Scrapes completed</span>
      <span class="value" id="stat-scrapes">—</span>
    </div>
    <div class="stat">
      <span class="label">Jobs in progress</span>
      <span class="value" id="stat-inprogress">—</span>
    </div>
    <div class="stat">
      <span class="label">Jobs pending</span>
      <span class="value" id="stat-pending">—</span>
    </div>
    <div class="stat">
      <span class="label">Classified</span>
      <span class="value" id="stat-classified">—</span>
    </div>
    <div class="stat">
      <span class="label">Awaiting classification</span>
      <span class="value" id="stat-unclassified">—</span>
    </div>
  </div>

  <h3>Workers</h3>
  <table id="worker-table">
    <thead>
      <tr><th>Worker</th><th>Location</th><th>Jobs completed</th></tr>
    </thead>
    <tbody id="worker-tbody"></tbody>
  </table>

  <div id="worker-map" style="height: 300px; margin-top: 1rem;"></div>

  <p id="status-updated"></p>
</section>
```

**Head — Leaflet CSS (add to `<head>`):**

```html
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
```

**JavaScript — add before `</body>`:**

```html
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
  // Initialize map once — centered on Ewa/Kapolei area, zoom 12
  const map = L.map('worker-map').setView([21.35, -158.07], 12);
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    attribution: '© OpenStreetMap contributors'
  }).addTo(map);

  const workerMarkers = {};  // worker_id → Leaflet marker

  async function fetchStatus() {
    try {
      const res = await fetch('/api/status');
      if (!res.ok) return;
      const d = await res.json();

      // Aggregate stat boxes
      document.getElementById('stat-scrapes').textContent =
        d.scrape_results.total.toLocaleString();
      document.getElementById('stat-inprogress').textContent =
        d.jobs.in_progress;
      document.getElementById('stat-pending').textContent =
        d.jobs.pending.toLocaleString();
      document.getElementById('stat-classified').textContent =
        d.sentiment_runs.total.toLocaleString();
      document.getElementById('stat-unclassified').textContent =
        d.sentiment_runs.unclassified.toLocaleString();

      // Worker table
      const tbody = document.getElementById('worker-tbody');
      tbody.innerHTML = '';
      const seenIds = new Set();

      for (const w of d.workers) {
        seenIds.add(w.id);

        // Table row
        const tr = document.createElement('tr');
        tr.innerHTML = `
          <td>${w.id}</td>
          <td>${w.label || '—'}</td>
          <td>${w.completed.toLocaleString()}</td>
        `;
        tbody.appendChild(tr);

        // Map marker — create or update
        if (w.lat != null && w.lon != null) {
          const tooltip = `${w.label || w.id}: ${w.completed.toLocaleString()} jobs`;
          if (workerMarkers[w.id]) {
            workerMarkers[w.id].setTooltipContent(tooltip);
          } else {
            workerMarkers[w.id] = L.circleMarker([w.lat, w.lon], {
              radius: 10,
              color: '#2563eb',
              fillColor: '#3b82f6',
              fillOpacity: 0.8,
            }).addTo(map).bindTooltip(tooltip, {permanent: true, direction: 'top'});
          }
        }
      }

      // Remove markers for workers no longer in response
      for (const id of Object.keys(workerMarkers)) {
        if (!seenIds.has(id)) {
          map.removeLayer(workerMarkers[id]);
          delete workerMarkers[id];
        }
      }

      const now = new Date().toLocaleTimeString();
      document.getElementById('status-updated').textContent =
        'Last updated: ' + now;
    } catch (e) {
      document.getElementById('status-updated').textContent =
        'Status unavailable';
    }
  }

  fetchStatus();
  setInterval(fetchStatus, 15000);
</script>
```

The map is centered on `[21.35, -158.07]` at zoom 12, which frames the Ewa/Kapolei/Makakilo area of Oahu. Markers persist across polls and update their tooltip count each cycle. Workers that disappear from the response have their markers removed. The page degrades gracefully if the fetch fails — stats stay at `—` and the map sits idle.

---

## Deployment order

1. Add `WORKER_LOCATIONS` JSON to `.env` on nalu01 (values are ready — see the coordinates table above)
2. Update `docker-compose.yml` coordinator environment block to pass `WORKER_LOCATIONS`
3. Add `/public/status` endpoint to `coordinator/main.py`, rebuild and redeploy coordinator
4. Change coordinator port binding from `127.0.0.1:8000` to `100.99.91.99:8000` in docker-compose.yml, redeploy
5. Verify from nalu01: `curl http://localhost:8000/public/status`
6. Verify from epee01: `curl http://100.99.91.99:8000/public/status`
7. Create `nginx.conf` at `/home/wikiwiki/wrangling/sentimentor-web/nginx.conf` on epee01
8. Create `docker-compose.yml` at `/home/wikiwiki/wrangling/sentimentor-web/docker-compose.yml` on epee01
9. Stop and remove the existing `sentimentor-web` container, bring up the compose service
10. Verify through nginx: `curl http://localhost:8080/api/status`
11. Update index.html in `/home/wikiwiki/wrangling/sentimentor-web/site/` with the status section, worker table, map HTML, Leaflet CSS/JS, and polling script
12. Open hatch.watch in a browser — confirm stats populate, worker table shows per-worker counts, map shows markers with tooltips, everything updates every 15 seconds

---

## Adding a new worker to the map

When a new worker joins (yours or a friend's):

1. Find the approximate city-center coordinates for their location (not their address)
2. Add an entry to `WORKER_LOCATIONS` in `.env` on nalu01:
   ```bash
   WORKER_LOCATIONS='{ ..existing.., "their-worker-id": {"lat": X.XX, "lon": -YYY.YY, "label": "Their City"} }'
   ```
3. Redeploy the coordinator: `docker compose up -d coordinator`

The new marker appears on the next poll cycle without any change to the HTML or nginx config.

---

## What is explicitly NOT in scope

- **Cloudflared tunnel** — not needed for this feature. The existing `external-api.md` covers tunnel setup for when you want `api.hatch.watch` publicly reachable for external workers or remote access.
- **Authentication on `/public/status`** — intentionally omitted. The data is aggregate counts and city-level locations only. If the site ever becomes public-facing, revisit whether this data needs protection.
- **Role-based API key checks** — the existing `/status` (auth required) is unchanged. Role-based restrictions for admin endpoints are a separate future concern documented in `external-api.md`.
- **WebSockets or SSE** — polling at 15s is sufficient for data that changes on the order of minutes.
- **Exact worker coordinates** — deliberately city-level only. Never put street-level coordinates in `WORKER_LOCATIONS`.

---

## Security notes

- `/public/status` is intentionally unauthenticated. Coordinates in the response are city-level — not precise enough to identify a location.
- The coordinator port is bound to nalu01's Tailscale IP (`100.99.91.99`) only, not `0.0.0.0`. Port 8000 is not reachable from the internet.
- All other coordinator endpoints remain behind API key auth. The port binding change does not affect that.
- `WORKER_LOCATIONS` is in `.env` which is gitignored — coordinates do not end up in version control.
- nginx on epee01 is the only intended client of nalu01's coordinator. No browser ever connects directly to nalu01.

---

## Open items

**5. The `by_worker` query only counts `completed` jobs**
The existing `get_status()` SQL counts completed jobs per worker (`WHERE status = 'completed'`). Workers currently `in_progress` on their first job won't appear in the workers list until that job completes. If all workers are restarted simultaneously, the table briefly shows no workers. This is acceptable behavior for a status display.

**6. `.env.example` should be updated**
When implementing, add a commented example line to `.env.example` so future deployments know `WORKER_LOCATIONS` exists:
```bash
# Worker locations for the status map (city-level coordinates, not street addresses)
# WORKER_LOCATIONS='{"worker-id": {"lat": 21.34, "lon": -158.05, "label": "City Name"}}'
```
Minor housekeeping, not a blocker.

---

## Review notes (second pass)

### Needs your attention

**A. What sits in front of nginx on epee01?** ✓ partially resolved
nginx binds to `127.0.0.1:8080` — something else on epee01 is accepting connections on 80/443 and proxying to port 8080. This is likely another cloudflared tunnel (the same pattern as nalu01 for `api.hatch.watch`). This feature doesn't require any change to whatever is in front of nginx — the `/api/status` proxy block is added to nginx itself, and whatever forwards to port 8080 continues to work unchanged. No action needed, but worth knowing the full picture.

### Ambiguities resolved (no action needed)

**C. `workerMarkers` cleanup loop** ✓ resolved
`Object.keys()` returns a snapshot array at call time, so deleting from `workerMarkers` inside the loop doesn't affect the iteration. Safe as written.

**D. `import json as _json` naming convention**
The underscore prefix on `_json` and `_worker_locations` is a Python convention for module-private names. It signals "this is an implementation detail, not part of the public API." It's fine and intentional — the existing `main.py` uses the same pattern nowhere, so it won't look inconsistent, but it won't cause any issues either. If you prefer, `import json` and `worker_locations` (no underscore) works identically.

**E. Coordinator workers list order is non-deterministic**
`by_worker` comes from a `GROUP BY claimed_by` query with no `ORDER BY`. The workers will appear in the table in whatever order PostgreSQL returns them, which may vary between requests. For a small number of workers this is fine — the table isn't sorted by anything meaningful anyway. Not a bug, just worth knowing if the order seems to shuffle between refreshes.

**F. Map center `[21.35, -158.07]` vs. actual worker coordinates**
The map center is `[21.35, -158.07]`. The two workers are at `21.3626, -158.0848` (Makakilo) and `21.3364, -158.0654` (Kapolei). At zoom 12 all three points are within roughly 3km of each other, so both markers will be comfortably visible on the initial load without panning. Good as-is.

**G. `tr.innerHTML` with worker data**
The worker table row is built with:
```js
tr.innerHTML = `<td>${w.id}</td><td>${w.label || '—'}</td><td>...</td>`;
```
`w.id` and `w.label` come from the coordinator's `/public/status` response, which is built from `WORKER_LOCATIONS` (a value you control in `.env`) and `by_worker` keys (which are `WORKER_ID` env vars you set on each worker container). Neither is user-supplied input, so there's no XSS risk here. Safe as written.

---

## Todo list

### Phase 1 — nalu01: coordinator changes

- [x] Add `WORKER_LOCATIONS` entry to `.env` on nalu01:
  ```
  WORKER_LOCATIONS='{"nalu01-scraper-1": {"lat": 21.3626, "lon": -158.0848, "label": "Makakilo"}, "nalu01-scraper-2": {"lat": 21.3364, "lon": -158.0654, "label": "Kapolei"}}'
  ```
- [x] Add `WORKER_LOCATIONS: ${WORKER_LOCATIONS:-{}}` to the coordinator's `environment` block in `docker-compose.yml`
- [x] Add `import json as _json` and `_worker_locations` module-level parsing to `coordinator/main.py`
- [x] Add `GET /public/status` endpoint to `coordinator/main.py`
- [x] Change coordinator port binding in `docker-compose.yml` from `127.0.0.1:8000:8000` to `100.99.91.99:8000:8000`
- [x] Rebuild and redeploy the coordinator: `docker compose up -d --build coordinator`
- [x] Verify endpoint locally on nalu01: `curl http://localhost:8000/public/status`
- [ ] Verify endpoint is reachable from epee01: `curl http://100.99.91.99:8000/public/status` ← deploy step, skip for local test
- [x] Add commented `WORKER_LOCATIONS` example to `.env.example`

### Phase 2 — epee01: nginx migration and proxy config

- [ ] Create `nginx.conf` at `/home/wikiwiki/wrangling/sentimentor-web/nginx.conf` with the `/api/status` proxy location and correct document root (`/usr/share/nginx/html`)
- [ ] Create `docker-compose.yml` at `/home/wikiwiki/wrangling/sentimentor-web/docker-compose.yml` with the `nginx:alpine` service, both volume mounts (site + nginx.conf), and port binding `127.0.0.1:8080:80`
- [ ] Stop and remove the existing container: `docker stop sentimentor-web && docker rm sentimentor-web`
- [ ] Bring up the compose service: `docker compose up -d` from `/home/wikiwiki/wrangling/sentimentor-web/`
- [ ] Verify the proxy works through nginx: `curl http://localhost:8080/api/status`

### Phase 3 — epee01: update index.html

- [x] Add Leaflet CSS link to `<head>` in `index.html`
- [x] Add the status section HTML (stat grid, workers table, map div, last-updated paragraph) to `index.html` body
- [x] Add Leaflet JS script tag before `</body>` in `index.html`
- [x] Add `STATUS_URL` dev/prod flag at top of polling script:
  ```js
  const STATUS_URL = window.location.hostname === 'localhost'
    ? 'http://localhost:8000/public/status'
    : '/api/status';
  ```
- [x] Add the polling script (map init, `fetchStatus()` using `STATUS_URL`, `setInterval`) before `</body>` in `index.html`
- [x] Remove the `STATUS_URL` dev flag before deploying to epee01 (or leave it — it's harmless in production since `hostname` won't be `localhost`)

### Phase 4 — end-to-end verification

- [ ] Open index.html in a browser (via `python3 -m http.server 8080` from site dir, then http://localhost:8080)
- [ ] Confirm stat boxes populate (scrapes, in progress, pending, classified, unclassified)
- [ ] Confirm worker table appears with worker IDs and job counts (no location labels locally — worker IDs don't match WORKER_LOCATIONS)
- [ ] Confirm map renders (no markers locally — expected; markers appear on nalu01 with correct WORKER_IDs)
- [ ] Wait 15 seconds — confirm all values update without a page reload
- [ ] Confirm graceful degradation: stop the coordinator, reload the page, verify stats show `—` and "Status unavailable" rather than a JS error
