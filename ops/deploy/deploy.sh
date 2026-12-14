#!/usr/bin/env bash
# usage: deploy.sh test|prod <commit sha> [true = don't wait for a running scan]
# Run verify.sh from hatch.deploy first; it decides which commits are allowed here.
# LOCAL_IMAGES=true uses images built on this machine, for rehearsals.
set -Eeuo pipefail

# Older versions, including the one macOS ships, carry on after a failed [[ ]] or (( )) check.
((BASH_VERSINFO[0] >= 5)) || { echo "needs bash 5; on a Mac: brew install bash" >&2; exit 1; }

unset target # dc() reads it, and "down --volumes" must never follow a stray value
stack=$1 sha=$2 now=${3:-false}
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=${HATCH_ROOT:-$(cd "$here/../../.." && pwd)}
dir=$root/$stack
registry=ghcr.io/ctlfsh/sentimentor
workers=(sentiment-worker scraper-worker-1 scraper-worker-2)
test_workers=(sentiment-worker scraper-worker-1) # one browser, to leave memory for prod
previous=$(cat "$dir/current" 2>/dev/null || true)
[[ -z $previous || $previous =~ ^[0-9a-f]{40}$ ]] || { echo "$dir/current is not a commit SHA" >&2; exit 1; }
changed=false

# shellcheck source=/dev/null
source "$root/deploy.env"

say() { echo "[$(date -u +%H:%M:%S)] $*"; }
die() { say "ERROR: $*" >&2; exit 1; }
dc() { "$here/compose.sh" "${target:-$stack}" "$@"; } # "target=prod idle" asks about the other stack
query() { dc exec -T postgres psql -U sentimentor -d sentimentor -v ON_ERROR_STOP=1 -Atc "$1" </dev/null; }
tool() { dc run --rm -T --no-deps scheduler python "$@" </dev/null; }

alert() {
    [[ -n ${ALERT_URL:-} ]] || return 0
    curl -fsS -o /dev/null -H "Title: $1" -d "$2" "$ALERT_URL" || say "alert not sent"
}

status() {
    dc exec -T coordinator python -c \
        "import urllib.request as u; print(u.urlopen('http://localhost:8000/public/status', timeout=20).read().decode())" \
        </dev/null
}

# Written in one step: an empty prod/current would look like a first deploy, with no backup and no way back.
set_current() {
    echo "$1" >"$dir/current.new"
    mv "$dir/current.new" "$dir/current"
}

queue_empty() {
    status | jq -e '.urls_awaiting == 0 and .jobs.in_progress == 0 and .sentiment_runs.unclassified == 0' >/dev/null
}

is_up() { [[ -n $(dc ps --quiet --status running "$1") ]]; }

# The scan is over only once its report is sent and the site rebuilt. Without a coordinator nothing can be scanned.
idle() {
    local running reported
    is_up coordinator || return 0
    # left stopped by a deploy that was killed: the queue can't empty
    is_up sentiment-worker || is_up scraper-worker-1 || is_up scraper-worker-2 || return 0
    queue_empty || return 1
    reported=$(query "SELECT NOT EXISTS (SELECT 1 FROM cycle_state
                      WHERE reported_at IS NULL OR reported_at < cycle_started_at)") || return 1
    [[ $reported == t ]] || return 1
    running=$(dc top scheduler) || return 1
    ! grep -qE 'tools/(refresh_views|sync_urls|cycle_report|fetch_traffic|build_site)\.py' <<<"$running"
}

stop_scheduler_when_idle() {
    local deadline=$((SECONDS + 6 * 3600))
    while true; do
        if idle; then
            dc stop scheduler
            # a scan may have started between the check and the stop
            if idle; then return; fi
            dc start scheduler
        fi
        ((SECONDS < deadline)) || die "the scan did not finish within 6 hours"
        say "a scan is running; checking again in 2 minutes"
        sleep 120
    done
}

# From an hour before the daily scan until ten minutes after it is due to start
scan_is_near() {
    local minute=$((10#$(date -u +%H) * 60 + 10#$(date -u +%M)))
    local since=$(((minute - ${SCAN_HOUR_UTC:-13} * 60 + 1440) % 1440))
    ((since >= 1380 || since < 10))
}

# A scan needs nearly all the memory Docker has, so the smoke scrape must not overlap one.
wait_for_prod_scan() {
    local deadline=$((SECONDS + 6 * 3600))
    [[ -f $root/prod/current ]] || return 0
    if ! target=prod status >/dev/null 2>&1; then
        say "prod isn't answering; not waiting for it"
        return 0
    fi
    while scan_is_near || ! target=prod idle; do
        ((SECONDS < deadline)) || die "prod's scan did not finish within 6 hours"
        say "prod is scanning or about to; checking again in 2 minutes"
        sleep 120
    done
}

# Chained, because bash ignores errors inside a function called from an "if", as the rollback does.
# Only fetches when needed, so going back works without a connection.
switch_to() {
    { git -C "$dir/repo" cat-file -e "$1^{commit}" 2>/dev/null || git -C "$dir/repo" fetch --quiet origin main; } &&
        git -C "$dir/repo" checkout --quiet --detach "$1" &&
        echo "IMAGE_TAG=$1" >"$dir/release.env"
}

migrate() { dc --profile tools run --rm -T tools python tools/migrate.py </dev/null; }

# Page and data change together; publish.sh takes the same lock.
refresh_site() {
    (
        flock 8
        tool tools/refresh_views.py
        tool tools/build_site.py --out web/site/data.new.json
        jq -e '.snapshots | length > 0' "$dir/site/data.new.json" >/dev/null
        mv "$dir/site/data.new.json" "$dir/site/data.json"
        cp "$dir/repo/web/site/index.html" "$dir/site/index.html"
    ) 8>"$dir/site.lock"
}

containers() {
    local ids
    mapfile -t ids < <(dc ps --quiet --all)
    docker inspect --format '{{.Name}} {{.State.Status}} restarts={{.RestartCount}}' "${ids[@]}" | sort
}

# Everything is up, and nothing restarts for a minute. Comparing counts allows for earlier restarts.
check_running() {
    local before after
    status >/dev/null
    before=$(containers)
    sleep 60
    after=$(containers)
    echo "$after"
    [[ $before == "$after" ]] || die "a container restarted or stopped"
    if grep -qv ' running ' <<<"$after"; then die "not every container is running"; fi
}

# nginx.conf is a mounted file on a fixed image, so compose sees no reason to restart it.
restart_web() { dc --profile web up -d --no-build --no-deps --force-recreate web; }

# The exact images that passed on test. A tag can be moved; a digest can't.
digests() {
    local name
    for name in coordinator sentiment-worker scraper-worker tools; do
        docker image inspect --format '{{join .RepoDigests "\n"}}' "$registry-$name:$sha" | grep "^$registry-$name@"
    done
}

# Only this project's images. Older versions can be pulled again.
prune_images() {
    local ref tag keep
    keep="$sha $previous $(cat "$root"/{test,prod}/current 2>/dev/null | tr '\n' ' ' || true)"
    docker image ls --format '{{.Repository}}:{{.Tag}}' | while read -r ref; do
        tag=${ref##*:}
        if [[ $ref == "$registry"-* && $tag =~ ^[0-9a-f]{40}$ && " $keep " != *" $tag "* ]]; then
            docker image rm "$ref" >/dev/null || true
        fi
    done
}

on_exit() {
    local code=$?
    trap - EXIT ERR
    trap '' INT TERM HUP # a second signal must not cut the rollback short
    ((code != 0)) || return 0
    set +e
    if [[ $stack == prod && $changed == true && -n $previous ]]; then
        say "going back to $previous"
        if switch_to "$previous" && dc up -d --no-build --wait --wait-timeout 180 && restart_web &&
            cp "$dir/repo/web/site/index.html" "$dir/site/index.html"; then
            # a new migration can break the old version while its containers look fine
            if (check_running); then
                alert "Prod deploy failed" "${sha:0:7} failed. Prod is back on ${previous:0:7}. The log is on GitHub."
            else
                alert "Prod needs a look" "${sha:0:7} failed. ${previous:0:7} is running again, but not properly."
            fi
        else
            alert "Prod is down" "${sha:0:7} failed, and going back to ${previous:0:7} failed too."
        fi
    else
        if [[ $stack == test ]]; then dc stop "${test_workers[@]}"; fi
        if [[ $stack == prod && -n $previous ]]; then dc start scheduler "${workers[@]}"; fi
        alert "Deploy to $stack failed" "${sha:0:7} was not deployed. The log is on GitHub."
    fi
    exit "$code"
}

deploy_test() {
    local dump ok
    # shellcheck disable=SC2012
    dump=$(ls -t "$root"/backups/*.sql.gz 2>/dev/null | head -n 1)
    [[ -n $dump ]] || die "no prod backup to copy"
    if [[ $now != true ]]; then wait_for_prod_scan; fi

    rm -f "$dir/current"
    [[ -f $dir/release.env ]] || echo "IMAGE_TAG=$sha" >"$dir/release.env"
    dc --profile web down --volumes --remove-orphans
    switch_to "$sha"
    dc up -d --wait postgres
    say "restoring $(basename "$dump")"
    gunzip -c "$dump" |
        dc exec -T postgres psql -q -U sentimentor -d sentimentor -v ON_ERROR_STOP=1 --single-transaction >/dev/null
    # the backup may hold a scan in progress; test must not continue it
    query "UPDATE urls SET needs_scraping = false; DELETE FROM jobs;" >/dev/null
    # an unchanged page keeps its labels, so remove a few: the smoke scrape must also exercise the model
    query "DELETE FROM sentiment_runs WHERE scrape_result_id IN (
           SELECT scrape_result_id FROM sentiment_runs GROUP BY 1 HAVING count(*) = 1
           ORDER BY max(created_at) DESC LIMIT 3)" >/dev/null
    migrate

    say "smoke scrape: 10 sites"
    dc --profile web up -d --no-build --wait --wait-timeout 180 coordinator web "${test_workers[@]}"
    check_running
    tool -c "import os, requests; requests.post(os.environ['COORDINATOR_URL'] + '/admin/start-cycle',
        params={'limit': 10, 'force': 'true', 'started_by': 'deploy-test'},
        headers={'X-API-Key': os.environ['ADMIN_KEY']}, timeout=30).raise_for_status()"
    sleep 30 # longer than the status cache
    for _ in {1..40}; do
        if queue_empty; then break; fi
        sleep 30
    done
    queue_empty || die "the smoke scrape did not finish in 20 minutes"
    # about a quarter of all sites fail on any day, so only a few have to load
    ok=$(status | jq '.this_run.good')
    ((ok >= 3)) || die "only $ok of 10 sites loaded"

    tool tools/cycle_report.py --dry-run
    refresh_site
    dc --profile web exec -T web wget -q -O /dev/null http://127.0.0.1/data.json </dev/null
    dc stop "${test_workers[@]}"

    mkdir -p "$dir/passed"
    if [[ ${LOCAL_IMAGES:-} == true ]]; then : >"$dir/passed/$sha"; else digests >"$dir/passed/$sha"; fi
    set_current "$sha"
    alert "Ready to review: ${sha:0:7}" "Test site: ${TEST_URL:-}. To ship it, run Deploy to prod with $sha"
}

deploy_prod() {
    [[ -f $root/test/passed/$sha ]] || die "$sha has not passed on test"

    if [[ ${LOCAL_IMAGES:-} != true ]]; then
        [[ $(digests) == "$(<"$root/test/passed/$sha")" ]] || die "the images are not the ones that passed on test"
    fi
    if [[ -z $previous && -n $(dc ps --quiet --all) ]]; then die "prod has containers but no prod/current"; fi

    if [[ -n $previous ]]; then
        dc up -d --wait --no-recreate postgres
        if [[ $now == true ]]; then dc stop scheduler; else stop_scheduler_when_idle; fi
        CONTAINER=hatch-prod-postgres-1 LOCAL_DIR=$root/backups REMOTE_HOST='' \
            NAME="predeploy-$(date -u +%Y%m%dT%H%M%SZ)-${sha:0:7}" "$here/../backup/sentimentor-backup.sh"
        dc stop "${workers[@]}"
    fi

    changed=true
    switch_to "$sha"
    dc up -d --wait postgres
    migrate
    dc up -d --no-build --wait --wait-timeout 180 --remove-orphans
    restart_web
    check_running
    refresh_site
    trap '' INT TERM HUP
    set_current "$sha"
    changed=false
    "$here/publish.sh" || say "publishing failed; the timer will retry"
    alert "Deployed ${sha:0:7}" "Prod is running the new version."
}

exec 9>"$root/deploy.lock"
flock -n 9 || die "another deploy is running"
trap on_exit EXIT
# on a signal alone, on_exit would see code 0 and do nothing
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# Before anything stops, so a missing image costs no downtime.
for name in coordinator sentiment-worker scraper-worker tools; do
    if [[ ${LOCAL_IMAGES:-} == true ]]; then
        docker image inspect "$registry-$name:$sha" >/dev/null
    else
        docker pull --quiet "$registry-$name:$sha"
    fi
done

case $stack in
    test) deploy_test ;;
    prod) deploy_prod ;;
    *) die "unknown stack $stack" ;;
esac
[[ ${LOCAL_IMAGES:-} == true ]] || prune_images || say "old images were not removed"
say "done"
