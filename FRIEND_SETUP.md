# Sentimentor Worker Setup

> **Not ready to hand out yet:** give a friend a `scraper`-role key only (bugfixes-updates-dec.md §5.1); finish `external-api.md` before sending this.

You need: Docker installed. Nothing else.

## Quick start (Docker)

    docker run -d \
      --name sentimentor-worker \
      --restart unless-stopped \
      -e COORDINATOR_URL=https://scraper.yourdomain.com \
      -e API_KEY=<your-key> \
      ghcr.io/ctlfsh/sentimentor-scraper-worker:latest

That's it. Check it's working:

    docker logs sentimentor-worker

You should see lines like `GET /work → job_id=42 url=...`

## Stop / remove

    docker stop sentimentor-worker && docker rm sentimentor-worker

## Fallback (no Docker)

    git clone https://github.com/ctlfsh/hatch.monitor
    cd hatch.monitor/scraper-worker
    python3 -m venv .venv && source .venv/bin/activate
    pip install -r requirements.txt
    playwright install --with-deps chromium
    COORDINATOR_URL=https://scraper.yourdomain.com API_KEY=<your-key> python3 worker.py

Note: `--with-deps` installs Chromium's Linux system libraries (libgbm, libnss3, etc.). Without it, Chromium silently fails to launch on stock Ubuntu/Debian. This path assumes Linux/macOS — on Windows, use the Docker path instead.

## Notes

- The worker uses about 300–500 MB RAM while running (Chromium).
- It will restart automatically after crashes.
- You can run it in the background with `docker compose` — see docker-compose.worker.yml in the repo.
- To get your API key, ask the project owner.
