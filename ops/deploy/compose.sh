#!/usr/bin/env bash
# usage: compose.sh test|prod <docker compose arguments>
set -euo pipefail

stack=$1
shift
[[ $stack == test || $stack == prod ]] || { echo "usage: compose.sh test|prod ..." >&2; exit 2; }
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
dir=${HATCH_ROOT:-$(cd "$here/../../.." && pwd)}/$stack

exec docker compose --project-name "hatch-$stack" --project-directory "$dir/repo" \
    --file "$dir/repo/docker-compose.yml" --env-file "$dir/.env" --env-file "$dir/release.env" "$@"
