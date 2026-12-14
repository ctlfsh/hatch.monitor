# Sentimentor Worker Setup

> **Not ready to hand out yet:** the coordinator has no public address yet. Give a friend a `scraper`-role key only.

You need: Docker installed. Nothing else.

## Quick start (Docker)

    curl -fsSO https://raw.githubusercontent.com/ctlfsh/hatch.monitor/main/scraper-worker/seccomp.json
    docker run -d \
      --name sentimentor-worker \
      --init --shm-size 2g \
      --cap-drop ALL --security-opt no-new-privileges --security-opt seccomp=seccomp.json \
      --restart unless-stopped \
      -e COORDINATOR_URL=https://scraper.yourdomain.com \
      -e API_KEY=<your-key> \
      ghcr.io/ctlfsh/sentimentor-scraper-worker:latest

`seccomp.json` lets Chromium use its own sandbox; without it, the browser won't start. Check it's working:

    docker logs sentimentor-worker

You should see lines like `GET /work → job_id=42 url=...`

## Stop / remove

    docker stop sentimentor-worker && docker rm sentimentor-worker

## Fallback (no Docker)

    git clone https://github.com/ctlfsh/hatch.monitor
    cd hatch.monitor/scraper-worker
    python3 -m venv .venv && source .venv/bin/activate
    pip install -r requirements.txt
    playwright install --with-deps chromium firefox
    COORDINATOR_URL=https://scraper.yourdomain.com API_KEY=<your-key> python3 worker.py

Note: `--with-deps` installs Chromium's Linux system libraries (libgbm, libnss3, etc.). Without it, Chromium silently fails to launch on stock Ubuntu/Debian. This path assumes Linux/macOS — on Windows, use the Docker path instead.

## Notes

- The worker uses about 300–500 MB RAM while running (Chromium).
- It will restart automatically after crashes.
- You can run it in the background with `docker compose` — see docker-compose.worker.yml in the repo, with `seccomp.json` next to it.
- To get your API key, ask the project owner.
