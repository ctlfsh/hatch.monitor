# External API Access — Enabling Remote Scraper Workers

This document covers everything needed to expose the coordinator's API externally so that scraper workers running on other machines (a friend's homelab, a VPS, a laptop) can connect to it over the internet.

The coordinator is already a complete REST API with API key authentication. The only things missing are:
1. A public HTTPS endpoint for it (right now it only listens on `127.0.0.1:8000`)
2. A key generated for the external worker
3. A compose file (or instructions) the external person can run

---

## Architecture Overview

```
[epee01]
  └─ nginx container → serves hatch.watch (index.html + data.json)
  └─ cloudflared tunnel → https://hatch.watch     (already running, no changes needed)

[nalu01]
  └─ coordinator (port 8000, localhost only)
  └─ cloudflared tunnel → https://api.hatch.watch (new — set up in Part 1)

[friend's machine / any node]
  └─ scraper-worker
       └─ COORDINATOR_URL=https://api.hatch.watch
       └─ API_KEY=<their key>
```

The two tunnels are completely independent. epee01 and nalu01 never talk to each other — Cloudflare's edge routes `hatch.watch` to epee01 and `api.hatch.watch` to nalu01 based on hostname. No changes are needed on epee01.

The worker is stateless — it only needs `COORDINATOR_URL` and `API_KEY`. It does not touch your database or have any access beyond what those two endpoints allow: `GET /work` and `POST /result`.

---

## Part 1: Cloudflare Tunnel Setup (on nalu01)

This is a fresh cloudflared install on nalu01. epee01's existing tunnel for `hatch.watch` is untouched.

### Prerequisites
- You have access to the Cloudflare dashboard for hatch.watch
- nalu01 is running and the coordinator is up (`docker compose ps` shows coordinator running)
- You are logged in as a user with sudo on nalu01

### 1a. Install cloudflared

```bash
# Add Cloudflare's package repo
curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | sudo tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null
echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared $(lsb_release -cs) main" | sudo tee /etc/apt/sources.list.d/cloudflared.list
sudo apt update && sudo apt install cloudflared
```

Verify:
```bash
cloudflared --version
```

### 1b. Authenticate cloudflared with your Cloudflare account

```bash
cloudflared tunnel login
```

This opens a browser window (or prints a URL to open manually). Log in to Cloudflare and select the `hatch.watch` zone. cloudflared will save a certificate to `~/.cloudflared/cert.pem`.

### 1c. Create a new tunnel

```bash
cloudflared tunnel create nalu01
```

Output will include a tunnel UUID. cloudflared saves a credentials file to `~/.cloudflared/<tunnel-id>.json`. Note the tunnel ID — you'll need it in the config.

List tunnels to confirm:
```bash
cloudflared tunnel list
```

### 1d. Create the tunnel config file

```bash
sudo mkdir -p /etc/cloudflared
sudo vim /etc/cloudflared/config.yml
```

Paste this, replacing `<tunnel-id>` with the UUID from step 1c:

```yaml
tunnel: <tunnel-id>
credentials-file: /root/.cloudflared/<tunnel-id>.json

ingress:
  - hostname: api.hatch.watch
    service: http://localhost:8000
  - service: http_status:404
```

The catch-all `http_status:404` at the end is required — cloudflared rejects configs without it.

If you ran `cloudflared tunnel login` as a non-root user, the credentials file will be in that user's home directory instead of `/root/.cloudflared/`. Adjust the path accordingly, or copy the file:
```bash
sudo cp ~/.cloudflared/<tunnel-id>.json /etc/cloudflared/<tunnel-id>.json
```
Then update `credentials-file` in config.yml to `/etc/cloudflared/<tunnel-id>.json`.

### 1e. Add the DNS record

Route `api.hatch.watch` to this tunnel:

```bash
cloudflared tunnel route dns nalu01 api.hatch.watch
```

This creates a CNAME record in Cloudflare DNS. Verify it appeared in the Cloudflare dashboard under DNS → Records — it should show `api` pointing to `<tunnel-id>.cfargotunnel.com`.

### 1f. Install and start cloudflared as a systemd service

```bash
sudo cloudflared --config /etc/cloudflared/config.yml service install
sudo systemctl enable cloudflared
sudo systemctl start cloudflared
```

Check it started cleanly:
```bash
sudo systemctl status cloudflared
sudo journalctl -u cloudflared -n 30
```

You should see `Connected to Cloudflare` in the logs with no errors.

### 1g. Verify the endpoint is reachable

From your local machine (not nalu01):
```bash
curl https://api.hatch.watch/healthz
```

Expected response: `{"ok":true}`

If you get a connection error, wait 30-60 seconds for DNS to propagate and try again. If it still fails, check the cloudflared logs on nalu01:
```bash
sudo journalctl -u cloudflared -f
```

---

## Part 2: Coordinator Binding (on nalu01)

Right now `docker-compose.yml` binds the coordinator port to `127.0.0.1` only:

```yaml
ports:
  - "127.0.0.1:8000:8000"
```

**You do not need to change this.** cloudflared connects to `localhost:8000` from inside nalu01 — it does not need the port exposed to the internet directly. The `127.0.0.1` binding stays as-is. This is correct and secure.

---

## Part 3: Generate a Key for the External Worker

Each external worker gets its own API key. This lets you revoke access for one person without affecting others.

```bash
cd /path/to/sentimentor-v2
docker compose --profile tools run --rm tools python tools/generate_key.py friend-scraper-1
```

Output:
```
Key for 'friend-scraper-1':
e9f1a2b3c4d5...

Add to keys.json: "e9f1a2b3c4d5...": "friend-scraper-1"
```

Add it to `coordinator/keys.json`:

```bash
vim coordinator/keys.json
```

Add the new entry:
```json
{
  "a3f8c2d1e4b5...": "scraper-1",
  "b9e7f1c0d2a4...": "scraper-2",
  "c1d2e3f4a5b6...": "sentiment",
  "d4e5f6a7b8c9...": "admin",
  "e9f1a2b3c4d5...": "friend-scraper-1"
}
```

Reload keys without restarting the coordinator:
```bash
docker compose exec coordinator kill -HUP 1
```

Confirm it loaded:
```bash
docker compose logs coordinator | tail -5
```

You should see: `Keys reloaded: 5 key(s)`

---

## Part 4: What to Send the External Person

Send them:
1. Their API key (the value you just generated)
2. The coordinator URL: `https://api.hatch.watch`
3. Instructions below (or point them at the repo + this section)

### Option A: Docker Compose (recommended)

This uses the pre-built scraper image from GitHub Container Registry — they do not need to clone the repo or build anything.

Create a `docker-compose.yml` on their machine:

```yaml
services:
  scraper-worker:
    image: ghcr.io/ctlfsh/sentimentor-scraper-worker:latest
    restart: unless-stopped
    environment:
      COORDINATOR_URL: https://api.hatch.watch
      API_KEY: <their-key>
      WORKER_ID: <their-machine-name>-scraper-1
    logging:
      driver: json-file
      options:
        max-size: "50m"
        max-file: "3"
```

Replace `<their-key>` with the key you generated and `<their-machine-name>` with something identifying (e.g. `johns-pc-scraper-1`). The `WORKER_ID` shows up in your coordinator logs and `/status` output so you know which worker did what.

Run it:
```bash
docker compose up -d
docker compose logs -f scraper-worker
```

They should see lines like:
```
2026-05-03 12:00:01 INFO [johns-pc-scraper-1] Starting. coordinator=https://api.hatch.watch
2026-05-03 12:00:03 INFO [johns-pc-scraper-1] GET /work → job_id=42 url=https://dhs.gov
```

### Option B: Multiple Workers on One Machine

If they want to run two parallel workers (doubles throughput per machine), they run two containers with separate worker IDs and the same key:

```yaml
services:
  scraper-worker-1:
    image: ghcr.io/ctlfsh/sentimentor-scraper-worker:latest
    restart: unless-stopped
    environment:
      COORDINATOR_URL: https://api.hatch.watch
      API_KEY: <their-key>
      WORKER_ID: johns-pc-scraper-1

  scraper-worker-2:
    image: ghcr.io/ctlfsh/sentimentor-scraper-worker:latest
    restart: unless-stopped
    environment:
      COORDINATOR_URL: https://api.hatch.watch
      API_KEY: <their-key>
      WORKER_ID: johns-pc-scraper-2
```

Or generate them a second key (`friend-scraper-2`) and use separate keys per worker.

### Option C: Running More Than One Person

Generate a separate key for each person/machine:
```bash
docker compose --profile tools run --rm tools python tools/generate_key.py alice-scraper-1
docker compose --profile tools run --rm tools python tools/generate_key.py bob-scraper-1
```

Add all keys to `coordinator/keys.json` and reload. Each person gets their own key — you can revoke one without affecting others.

---

## Part 5: Monitoring External Workers

Once external workers are running, they show up in `/status` like any other worker. Their `WORKER_ID` appears in the `by_worker` field:

```bash
curl -H "X-API-Key: <your-admin-key>" https://api.hatch.watch/status
```

```json
{
  "jobs": {"pending": 800, "in_progress": 4, "completed": 390, "failed": 0},
  "urls": {"total": 1193, "active": 1193},
  "by_worker": {
    "nalu01-scraper-1": 150,
    "nalu01-scraper-2": 148,
    "johns-pc-scraper-1": 92
  }
}
```

To watch coordinator logs including requests from external workers:
```bash
docker compose logs -f coordinator
```

Each request logs the worker name, endpoint, and result.

---

## Part 6: Revoking Access

To cut off an external worker:

1. Remove their entry from `coordinator/keys.json`:
   ```bash
   vim coordinator/keys.json
   ```
2. Reload:
   ```bash
   docker compose exec coordinator kill -HUP 1
   ```

Their next request to the coordinator will get a `401 Unauthorized`. The worker will log the error and back off but keep retrying — they need to stop the container on their end, but you've cut off their access immediately.

---

## Part 7: Security Considerations

### What external workers can and cannot do

The `require_api_key` middleware in the coordinator lets any valid key call any endpoint. An external scraper key has access to:
- `GET /work` — claim a scrape job
- `POST /result` — post a scrape result
- `GET /sentiment-work` — claim sentiment work (unintended but harmless)
- `POST /sentiment-result` — post a sentiment classification (unintended but harmless)
- `GET /status` — see overall system state
- `POST /admin/reload-keys` — **reload the keys file** (see note below)
- `POST /admin/reset-failed` — reset failed jobs

**Key concern:** Right now all keys have equal privileges. An external person with any valid key can call `/admin/reload-keys` and `/admin/reset-failed`. These are low-risk (reload-keys reads from your server's filesystem; reset-failed just requeues jobs) but not ideal.

**If you want to restrict this** in a future iteration: add a `role` field to the keys.json entries and check it in the admin endpoints. Example:

```json
{
  "e9f1a2b3c4d5...": {"name": "friend-scraper-1", "role": "scraper"},
  "d4e5f6a7b8c9...": {"name": "admin", "role": "admin"}
}
```

Then in `main.py`, check `api_keys[key]["role"] == "admin"` before allowing admin endpoints. This is not required right now but worth doing before you have many external workers.

### HTTPS
cloudflared handles TLS — all traffic to `api.hatch.watch` is encrypted in transit. Workers never connect to plaintext HTTP.

### Rate limiting
There is no rate limiting on the coordinator right now. An external worker running 10 containers could flood your coordinator with requests. In practice this isn't a problem at current scale (1,193 URLs, 60s domain throttle means there's a natural ceiling on how fast work is consumed), but something to be aware of if you have many external contributors.

---

## Part 8: GitHub Actions — Keeping the Image Updated

The scraper worker image at `ghcr.io/ctlfsh/sentimentor-scraper-worker:latest` is what external workers pull. It needs to be kept current when you change `scraper-worker/`.

Check if the build workflow exists and is working:
```bash
cat .github/workflows/build-scraper-worker.yml
```

If it's set to trigger on push to `main` for changes to `scraper-worker/`, new pushes will automatically rebuild and push the image. External workers will get the update the next time they `docker compose pull && docker compose up -d`.

To notify external workers of an update, tell them to run:
```bash
docker compose pull
docker compose up -d
```

---

## Summary Checklist

**On nalu01 (one-time setup):**
- [ ] Install cloudflared
- [ ] `cloudflared tunnel login` → authenticate with Cloudflare account
- [ ] `cloudflared tunnel create nalu01` → note the tunnel UUID
- [ ] Create `/etc/cloudflared/config.yml` with `api.hatch.watch` → `localhost:8000`
- [ ] `cloudflared tunnel route dns nalu01 api.hatch.watch`
- [ ] `sudo cloudflared --config /etc/cloudflared/config.yml service install`
- [ ] `sudo systemctl enable cloudflared && sudo systemctl start cloudflared`
- [ ] Verify: `curl https://api.hatch.watch/healthz` returns `{"ok":true}`

**For each new external worker:**
- [ ] Generate key: `docker compose --profile tools run --rm tools python tools/generate_key.py <name>`
- [ ] Add to `coordinator/keys.json`
- [ ] Reload: `docker compose exec coordinator kill -HUP 1`
- [ ] Send them: key + `COORDINATOR_URL=https://api.hatch.watch` + the compose snippet from Part 4

**Optional hardening (future):**
- [x] Add role-based key checks so scraper keys can't call admin endpoints (Dec 2026, bugfixes-updates-dec.md §5.1)
- [ ] Add rate limiting if you have many external contributors
