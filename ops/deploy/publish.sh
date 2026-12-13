#!/usr/bin/env bash
# Copy prod's page and data to the public web server. Alerts on the third failure in a row.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=${HATCH_ROOT:-$(cd "$here/../../.." && pwd)}
site=$root/prod/site
failures=$root/prod/publish-failures
# shellcheck source=/dev/null
source "$root/deploy.env"
[[ -n ${PUBLISH_DEST:-} ]] || { echo "PUBLISH_DEST is empty; nothing to publish"; exit 0; }

publish() {
    jq -e '.snapshots | length > 0' "$site/data.json" >/dev/null &&
        rsync -a --delay-updates -e "ssh -i $PUBLISH_KEY -o BatchMode=yes -o ConnectTimeout=10" \
            "$site/index.html" "$site/data.json" "$PUBLISH_DEST"
}

exec 8>"$root/prod/site.lock"
flock 8
if publish; then
    rm -f "$failures"
    exit 0
fi
count=$(($(cat "$failures" 2>/dev/null || echo 0) + 1))
echo "$count" >"$failures"
if ((count == 3)) && [[ -n ${ALERT_URL:-} ]]; then
    curl -fsS -o /dev/null -H "Title: The public site is not updating" \
        -d "Copying to the web server failed 3 times in a row." "$ALERT_URL" || true
fi
exit 1
