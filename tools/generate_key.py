"""Generate an API key and print its coordinator/keys.json entry.

Usage: python tools/generate_key.py <name> <role>     (role: admin | scraper | sentiment)
"""
import json
import secrets
import sys

ROLES = ("admin", "scraper", "sentiment")

name = sys.argv[1] if len(sys.argv) > 1 else input("Name (e.g. scraper-3): ")
role = sys.argv[2] if len(sys.argv) > 2 else input(f"Role {ROLES}: ")
if role not in ROLES:
    sys.exit(f"role must be one of {ROLES}")
key = secrets.token_hex(32)
print(f"\nKey for '{name}' ({role}):\n{key}\n")
print("Add to coordinator/keys.json:")
print(f'  "{key}": {json.dumps({"name": name, "role": role})}')
