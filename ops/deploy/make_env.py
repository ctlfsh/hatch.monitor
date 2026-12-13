"""Create a stack's .env and keys.json from the live .env. Prints setting names, never values.

Usage: make_env.py <live .env> <HATCH_ROOT> test|rehearsal|prod

test and rehearsal get their own passwords and keys, and can't send alerts or start a full scan.
rehearsal is a practice prod. prod keeps the live keys and settings.
"""
import json
import os
import secrets
import sys
from pathlib import Path

PORTS = {"test": ("8180", "8100", "5433"), "rehearsal": ("8380", "8300", "5435"), "prod": ("8080", "8000", "5432")}
KEYS = {"SCRAPER_KEY_1": ("scraper-1", "scraper"), "SCRAPER_KEY_2": ("scraper-2", "scraper"),
        "SENTIMENT_KEY": ("sentiment-1", "sentiment"), "ADMIN_KEY": ("admin", "admin")}


def read_env(path: Path) -> dict[str, str]:
    lines = [line for line in path.read_text().splitlines() if "=" in line and not line.startswith("#")]
    return {name: value for name, value in (line.split("=", 1) for line in lines)}


def overrides(stack: str, folder: Path) -> dict[str, str]:
    web, coordinator, postgres = PORTS[stack]
    env = {"WEB_PORT": web, "COORDINATOR_PORT": coordinator, "POSTGRES_PORT": postgres,
           "SITE_DIR": str(folder / "site"), "KEYS_PATH": str(folder / "keys.json"),
           "HOST_UID": str(os.getuid()), "HOST_GID": str(os.getgid())}
    if stack != "test":
        env["COMPOSE_PROFILES"] = "web"
    if stack != "prod":
        env |= {"CYCLE_URL_LIMIT": "10", "ALERT_WEBHOOK_URL": "", "HEALTHCHECK_PING_URL": "", "DAP_API_KEY": "",
                "POSTGRES_PASSWORD": secrets.token_hex(24)}
        env |= {name: secrets.token_hex(32) for name in KEYS}
    if stack == "rehearsal":
        env["SCHEDULER_CHECK_SECONDS"] = "60"
    return env


def write_private(path: Path, text: str) -> None:
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)


def main() -> None:
    if len(sys.argv) != 4 or sys.argv[3] not in PORTS:
        sys.exit(__doc__)
    live, root, stack = Path(sys.argv[1]), Path(sys.argv[2]).resolve(), sys.argv[3]
    folder = root / ("test" if stack == "test" else "prod")
    (folder / "site").mkdir(parents=True, exist_ok=True)
    env = read_env(live)
    env.pop("DATABASE_URL", None)
    env |= overrides(stack, folder)
    write_private(folder / ".env", "".join(f"{name}={value}\n" for name, value in env.items()))
    keys = {env[name].strip("\"'"): {"name": who, "role": role} for name, (who, role) in KEYS.items()}
    write_private(folder / "keys.json", json.dumps(keys, indent=2) + "\n")
    print(f"{folder}: wrote .env ({', '.join(sorted(env))}) and keys.json")


if __name__ == "__main__":
    main()
