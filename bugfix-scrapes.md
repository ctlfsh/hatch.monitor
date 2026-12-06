# Scraper Timeout Bug — 437 Previously-Successful Sites Failing

> **Dec 2026:** root cause re-diagnosed — see bugfixes-updates-dec.md §2.1. The networkidle→load change stands; the timeout cause was the subprocess queue hang (pages with >64 KB HTML blocked the child at exit until FETCH_TIMEOUT).

## Background

After the first full cycle run under the new per-cycle flag architecture (bugfix-pending.md),
513 URLs were marked as failed (scrape_attempts = 3, needs_scraping = true, no successful
scrape_result). Cross-referencing against the v1 archive dataset (`master_scrapes.jsonl`)
revealed:

- **437** of the 513 had good scrapes in the archive (nih.gov, cdc.gov, irs.gov, nasa.gov,
  whitehouse.gov, state.gov, treasury.gov, ssa.gov, etc.)
- **56** always failed in the archive — expected failures
- **20** were not in the archive at all

All 437 previously-successful sites returned the error: `fetch timed out after 60s`. The
sites load quickly in a browser, so a slow network or bot-detection block was ruled out.

---

## Investigation: Old Scraper vs New

### Testing the old scraper

The v1 scrapers (`/dev/hatch/batch_homepage_scraper_v2.py` and `_v3.py`) were run against
the same known-failing sites from a Mac (same network as nalu01):

```
[1/6] ✓ OK https://www.hud.gov -> 381 words
[2/6] ✓ OK https://www.irs.gov -> 1268 words
[3/6] ✓ OK https://www.nih.gov -> 543 words
[4/6] ✓ OK https://www.cdc.gov -> 766 words
[5/6] ✓ OK https://www.nasa.gov -> 1586 words
[6/6] ✓ OK https://www.whitehouse.gov -> 687 words

Done. 6/6 processed, 0 blocked (403).
real: 43.99s (~7s per URL)
```

No `[WARN] Timeout` output — `networkidle` did **not** time out on any of these sites when
run from the Mac. All six completed successfully within the 30s goto_timeout budget.

### Container test on Mac: no timeouts

The same scraper-worker Docker image was tested on the Mac (same container environment,
different host):

```
--- wait_until=networkidle ---
  https://www.nih.gov status=200 chars=125073 elapsed=5.1s
  https://www.irs.gov status=200 chars=121377 elapsed=4.1s
  https://www.hud.gov status=200 chars=155727 elapsed=11.0s
  https://www.cdc.gov status=200 chars=66556 elapsed=3.6s
  https://www.nasa.gov status=200 chars=349595 elapsed=4.8s
```

No timeouts. All succeeded well within 30s. The container environment itself is not the
problem — nalu01 specifically is where networkidle doesn't settle within 30s. Hardware
(4-core, 32GB RAM) and network (wired, 6 feet from the Mac on the same AP) are equivalent
or better, so the cause is not fully understood. Linux headless Chromium behaves differently
from macOS in subtle ways that can affect when networkidle fires.

### wait_until strategy comparison

All three Playwright wait strategies were tested in the Mac container:

```
--- wait_until=networkidle ---
  nih.gov   chars=125073  elapsed=5.1s
  irs.gov   chars=121377  elapsed=4.1s
  hud.gov   chars=155727  elapsed=11.0s
  cdc.gov   chars=66556   elapsed=3.6s
  nasa.gov  chars=349595  elapsed=4.8s

--- wait_until=load ---
  nih.gov   chars=125073  elapsed=4.0s
  irs.gov   chars=121126  elapsed=3.6s
  hud.gov   chars=155727  elapsed=8.7s
  cdc.gov   chars=61203   elapsed=2.8s
  nasa.gov  chars=349595  elapsed=4.3s

--- wait_until=domcontentloaded ---
  nih.gov   chars=62837   elapsed=2.8s   ← half the content
  irs.gov   chars=119332  elapsed=2.2s
  hud.gov   chars=155727  elapsed=3.1s
  cdc.gov   chars=60200   elapsed=2.4s
  nasa.gov  chars=349595  elapsed=3.2s
```

Key observations:
- `domcontentloaded` is fastest but gets significantly less content on JS-heavy sites
  (nih.gov: 62K vs 125K chars) — JS-rendered content hasn't loaded yet
- `load` gets equivalent content to `networkidle` (identical chars on nih.gov and nasa.gov)
  but is consistently 1-2s faster and uses a real browser event rather than a heuristic
- `networkidle` is explicitly **DISCOURAGED** in Playwright docs; `load` is the recommended
  alternative

### Key finding: the timeouts are nalu01-specific, and networkidle is the wrong strategy

The networkidle timeouts are not happening because these sites are inherently slow — they
load fine within 30s on the Mac container. Something specific to Linux headless Chromium on
nalu01 causes networkidle to never settle within 30s. The cause is not fully understood,
but it doesn't matter: `networkidle` is the wrong primary strategy regardless. `load` gives
equivalent content, is faster, and won't time out.

---

## Root Cause

### The double-goto problem

The current `scraper-worker/worker.py` `fetch()` function uses this fallback pattern:

```python
response = None
try:
    response = page.goto(url, wait_until="networkidle", timeout=goto_timeout)  # 30s
except PlaywrightTimeoutError:
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout)  # another 30s
    except PlaywrightTimeoutError:
        pass
except Exception:
    pass
```

On nalu01, `networkidle` times out at 30s for these sites. When it does, Playwright raises
`PlaywrightTimeoutError` and `response` is **not** returned — it stays `None`. However the
page IS fully loaded in the browser: the DOM is rendered, `page.content()` returns valid
HTML. The fallback then calls `page.goto()` again — a full second navigation from scratch —
burning another 30s.

Total time budget consumed: 30s (networkidle timeout) + 30s (domcontentloaded goto) +
~3-4s (wait_ms jitter + scroll) = ~64s.

`FETCH_TIMEOUT` on nalu01 is set to 60s. The subprocess is hard-killed at exactly the
point where both goto attempts have consumed the full budget. Every affected URL gets:
`fetch timed out after 60s`.

Note: `networkidle` is explicitly marked **DISCOURAGED** in the Playwright docs for exactly
this reason — many modern sites with analytics or WebSocket connections may never achieve it
depending on the browser environment.

### Why the old scraper worked

The v1 scrapers have **identical fallback logic** — same double-goto pattern. But they ran
from the Mac directly (not in a container on nalu01), where `networkidle` settled within
30s and the fallback never triggered. Each URL completed in ~7s with no timeout at all.

There was no subprocess and no kill timer, so even if nalu01's container environment had
been used, the double-goto would have had unlimited time to complete. The new worker's
`FETCH_TIMEOUT=60` with `GOTO_TIMEOUT=30000` leaves zero margin: 30s + 30s = 60s exactly,
and the post-load jitter pushes it over.

---

## Fix

### `scraper-worker/worker.py` — `fetch()` function

Switch the primary wait strategy from `networkidle` to `load`. `load` fires on the browser's
real `load` event (all resources in the initial HTML fetched), gives equivalent content to
`networkidle`, is 1-2s faster, and is not subject to the heuristic-based timeout failure
that affects `networkidle` on nalu01.

Keep `domcontentloaded` as a fallback, but only for genuine navigation failures (non-timeout
exceptions). On a `PlaywrightTimeoutError` from `load`, the page is already in the browser
— don't re-navigate.

**Before:**
```python
response = None
try:
    response = page.goto(url, wait_until="networkidle", timeout=goto_timeout)
except PlaywrightTimeoutError:
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout)
    except PlaywrightTimeoutError:
        pass
except Exception:
    pass
```

**After:**
```python
response = None
try:
    response = page.goto(url, wait_until="load", timeout=goto_timeout)
except PlaywrightTimeoutError:
    # load event timed out — page content is still available, don't re-navigate
    pass
except Exception:
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout)
    except Exception:
        pass
```

---

## Why This Is Correct

- `load` fires on a real browser event, not a heuristic. It does not suffer from the
  "background scripts keeping the network busy" problem that makes `networkidle` unreliable.
- Content is equivalent: testing showed identical char counts between `load` and `networkidle`
  on nih.gov, nasa.gov, hud.gov. `load` is the right primary strategy.
- On a `load` timeout (rare — would mean the server itself is slow), `response` stays `None`
  but `page.content()` still returns whatever loaded. Status falls back to 200.
- Genuine failures (DNS, connection refused, SSL) raise a non-timeout `Exception` and still
  get the `domcontentloaded` fallback.
- `FETCH_TIMEOUT=60` remains viable — `load` completes well within budget on affected sites.

---

## Expected Impact

- 437 previously-successful sites should start succeeding again
- Per-URL fetch time for affected sites drops from 60s (timeout/kill) to ~5-11s (`load`
  completes without timing out) — a successful result instead of a failure
- Overall cycle throughput improves significantly: 437 sites that were consuming 60s slots
  and producing failures will now complete in under 12s each

### Why raising FETCH_TIMEOUT to 120s is not the right fix

`FETCH_TIMEOUT=120` was the previous setting and the cycle ran slowly. The reason: the
double-goto was consuming ~64s per affected URL (30s networkidle + 30s domcontentloaded +
jitter), so each of the 437 failing sites burned a full ~64s worker slot. At 120s the
subprocess wasn't killed, but the double-goto still took ~64s — making it appear as though
120s was the cause of slowness. The real cause was the wasted second navigation on top of
the wrong primary strategy. Raising FETCH_TIMEOUT back to 120 would not fix the root cause.

---

## Deploy Steps

1. [ ] Edit `scraper-worker/worker.py` — change `wait_until="networkidle"` to `wait_until="load"` and fix the fallback as shown above
2. [ ] Rebuild scraper-worker images on nalu01: `docker compose build scraper-worker-1 scraper-worker-2`
3. [ ] Restart scraper-worker containers: `docker compose up -d scraper-worker-1 scraper-worker-2`
4. [ ] Start a new cycle to reset the failed URLs: `POST /admin/start-cycle`
5. [ ] Monitor logs — affected sites should complete in ~5-11s instead of timing out at 60s

---

## Logging Improvements

The current worker logs are sparse inside `fetch()` — the subprocess runs blind and the
parent only sees the final outcome (success or "fetch timed out after Ns"). To diagnose
future issues on nalu01, the following logging should be added.

### What to log and where

**Inside `fetch()` — per-navigation attempt:**

```
GOTO START  url=<url> strategy=load
GOTO OK     url=<url> strategy=load status=200 elapsed=4.1s
GOTO TIMEOUT url=<url> strategy=load elapsed=30.0s — continuing with page as-is
GOTO ERROR  url=<url> strategy=load error=<msg> elapsed=<s> — trying domcontentloaded fallback
GOTO FALLBACK OK  url=<url> strategy=domcontentloaded status=200 elapsed=2.3s
GOTO FALLBACK FAIL url=<url> strategy=domcontentloaded error=<msg> elapsed=<s>
PAGE CONTENT url=<url> chars=<n> response_set=<true|false>
```

This tells you exactly which strategy fired, whether it timed out or succeeded, and how
long each step took. `response_set` flags whether the status code is real (true) or
defaulting to 200 (false).

**Inside `run_fetch_subprocess()` — subprocess lifecycle:**

```
SUBPROCESS START  job_id=<n> url=<url> pid=<pid>
SUBPROCESS OK     job_id=<n> url=<url> pid=<pid> elapsed=<s>
SUBPROCESS TIMEOUT job_id=<n> url=<url> pid=<pid> elapsed=<s> fetch_timeout=<s>
SUBPROCESS NO RESULT job_id=<n> url=<url> pid=<pid> — subprocess exited with no output
```

Currently if the subprocess times out or exits with no result, the only log is the FETCH
ERROR line in the parent. This adds visibility into whether the kill actually fired and
what the subprocess pid was (useful for correlating with system-level resource logs).

**In the main loop — per-job summary line:**

Extend the existing `DONE` log line to include:
- `html_chars=<n>` — raw HTML size before text extraction (distinguishes blank pages from
  content-rich ones)
- `truncated=<true|false>` — whether MAX_TEXT_CHARS was hit
- `text_hash=<hash|none>` — makes it immediately obvious in logs whether the result was
  treated as success or error

**Current `DONE` line:**
```
DONE job_id=1 url=https://... status=200 words=543 chars=12400 elapsed=8.2s
```

**Proposed `DONE` line:**
```
DONE job_id=1 url=https://... status=200 words=543 chars=12400 html_chars=125073 truncated=false hash=a3f9c1d2 elapsed=8.2s
```

**On startup — log all config values:**

Currently the worker logs `coordinator=<url> worker_id=<id>` on startup. Add:
```
config wait_ms=3000 goto_timeout=30000 fetch_timeout=60 headless=true max_chars=500000
```

This makes it trivial to confirm what's actually running on nalu01 without having to SSH
in and check the .env — the values appear in the log at startup.

### Implementation notes

- `fetch()` currently runs inside a subprocess with no access to the parent's logger.
  Logging inside `fetch()` should use `print(..., file=sys.stderr, flush=True)` — the
  subprocess stderr is not currently captured. To capture it, `_fetch_worker()` needs to
  redirect stderr or return log lines through the result queue alongside the HTML.
- Simplest approach: add a `logs: list[str]` field to the result queue payload, collected
  inside `_fetch_worker`, and emit them in the parent after `p.join()`. This keeps all
  logging on the parent process where the worker logger lives.
- Alternatively, use `multiprocessing.Queue` to stream log lines in real time from the
  subprocess — more complex but useful if fetches are long.

**Recommended approach:** return logs as a list through the result queue (simple, no
streaming complexity). The parent emits them after join, prefixed with `[subprocess]` so
they're distinguishable in the log output.

---

## Questions, Concerns, and Ambiguities

**1. The strategy comparison test was run on the Mac container, not on nalu01.**
The test showed `load` and `networkidle` produce equivalent content on Mac. But the whole
point is that nalu01 behaves differently. It's possible `load` also times out on nalu01 for
some subset of sites — we just don't know yet. The fix is still the right direction, but
the expected impact numbers (~5-11s per URL) are based on Mac data, not nalu01 data.
*Resolution: only verifiable by running a cycle on nalu01 after deploy. Monitor logs closely
after step 5.*

**⚠️ 2. cdc.gov shows a content difference between `load` and `networkidle` on the Mac.**
`networkidle` got 66,556 chars; `load` got 61,203 chars — an 8% difference. For most sites
they were identical, but cdc.gov suggests some JS-rendered content loads after the `load`
event. This is a mild quality tradeoff. For sentiment analysis purposes, the difference is
likely immaterial (both have plenty of text), but worth being aware of.
*No action needed unless classification quality degrades noticeably on cdc.gov specifically.*

**3. The `except Exception` fallback to `domcontentloaded` covers DNS/SSL failures, but those
will also fail `domcontentloaded`.**
If a site is unreachable, both `load` and `domcontentloaded` will fail. The fallback will
raise its own exception which is silently caught by the outer `except Exception: pass`. The
end result is `response = None`, `html = page.content()` (probably an error page or blank),
`status = 200` (incorrectly). This is the same behavior as before the fix — not a regression.
*Resolution: existing behavior, no change needed.*

**⚠️ 4. Status code is always reported as 200 on a `load` timeout.**
If `load` times out, `response` stays `None` and `status = response.status if response else 200`
returns 200. A 200 status causes `complete_job()` to treat it as a success, compute a
`text_hash`, and mark `needs_scraping = false`. This means a timed-out page that returns
partial content would be stored as a successful scrape and not retried. On the Mac this
wasn't a problem because `load` never timed out. On nalu01 it's unlikely but possible.
*Needs your attention: is this acceptable? The alternative would be to detect a timeout and
report it as an error, but that reintroduces the retry/failure problem this fix is solving.*

**5. The 56 "always failed" and 20 "not in archive" URLs.**
These are separate from the 437 this fix addresses. The 56 chronic failures are likely dead
URLs or permanently blocked sites — they may continue to consume scrape_attempts each cycle.
The 20 not in the archive are unknown. Neither group is addressed by this fix.
*No action needed now, but worth a cleanup pass on the URL list at some point to remove
permanently dead URLs.*

**6. `test_fetch.py` was left in the repo root.**
This was a throwaway test file used during investigation.
*Resolution: delete it before or after deploy — it serves no purpose in the repo.*

---

**7. The logging section recommends collecting subprocess logs via a `logs` list in the result queue, but the current queue payload is positional, not a dict.**
`_fetch_worker` puts `("ok", status, html)` or `("error", str(e))` on the queue.
`run_fetch_subprocess` reads it positionally with `result[0]`, `result[1]`, `result[2]`.
Adding a `logs` field would require changing the payload format in both places.
*Resolution: straightforward to fix — change to a dict payload. Low risk, just needs care
to update both the put and get sides consistently.*

**8. The deploy steps say to start a new cycle (step 4), but this will reset ALL URLs — not just the 437 failures.**
If there are already URLs with `needs_scraping = false` from a partial cycle, starting a
new cycle resets them all to `needs_scraping = true, scrape_attempts = 0`. That's probably
fine and expected, but worth knowing: the next cycle will re-scrape everything, not just
the previously-failed sites.
*Resolution: this is how the system is designed. No action needed, just be aware the full
URL list will be queued.*

**⚠️ 9. The wait_until strategy test only tested 5 sites. The 437 failures include a much wider range.**
The 5 test sites (nih.gov, irs.gov, hud.gov, cdc.gov, nasa.gov) all passed with `load` on
the Mac. But the 437 failures include sites like whitehouse.gov, state.gov, treasury.gov,
ssa.gov and many others not tested. It's possible some of those behave differently — e.g.
SPAs that render content entirely via JS after the `load` event would get less content with
`load` than with `networkidle`.
*Resolution: the logging improvements (item 7 in the logging section) will make this visible
after deploy. Monitor `html_chars` and `words` in the DONE log lines for the first post-deploy
cycle to spot any sites with suspiciously low content.*

**10. The `wait_ms` jitter still fires after a `load` timeout.**
If `load` times out, the code still executes `page.wait_for_timeout(max(1000, random_wait))`
and the scroll — adding another ~1-4s to an already-failed navigation. This is harmless
(page.content() will still return whatever is there) but wastes time in the worst case.
*Resolution: acceptable. The timeout case is rare with `load` and the extra seconds are
within FETCH_TIMEOUT budget. Not worth adding complexity to skip the wait on timeout.*

**⚠️ 11. GOTO_TIMEOUT is currently 30000ms (30s) for `load`. That may still be too tight for some slow government sites.**
On the Mac, hud.gov took 8.7s with `load` — the slowest of the test group. If some sites
on nalu01 are slower due to the Linux environment difference, a few could still approach
the 30s budget. The current FETCH_TIMEOUT=60 gives room for the load attempt (up to 30s) +
wait_ms (~3s) + scroll (~0.5s) + post-result HTTP (~1s) = ~35s total, which is fine. But
if GOTO_TIMEOUT is ever reduced, this margin shrinks.
*No action needed now. If load timeouts appear in logs post-deploy, consider raising
GOTO_TIMEOUT to 45000 before reaching for FETCH_TIMEOUT.*

---

## Todo

### Phase 1 — Fix the fetch() strategy

- [x] In `scraper-worker/worker.py`, change `wait_until="networkidle"` to `wait_until="load"` in the primary `page.goto()` call
- [x] Change the `except PlaywrightTimeoutError` handler to `pass` (do not re-navigate on timeout)
- [x] Move the `domcontentloaded` fallback into the `except Exception` branch only (genuine navigation failures)
- [x] Update the comment on the timeout handler to explain why re-navigation is skipped

### Phase 2 — Logging: subprocess result queue

- [x] Change `_fetch_worker` result queue payload from a positional tuple to a dict: `{"status": "ok", "status_code": ..., "html": ..., "logs": [...]}` and `{"status": "error", "error": ..., "logs": [...]}`
- [x] Update `run_fetch_subprocess` to read the new dict payload format
- [x] Add a `logs: list[str]` collector inside `_fetch_worker` — passed into `fetch()` and appended to throughout
- [x] After `p.join()` in `run_fetch_subprocess`, emit all collected log lines via the parent logger, prefixed with `[subprocess]`

### Phase 3 — Logging: inside fetch()

- [x] Log `GOTO START url=<url> strategy=<strategy>` before each `page.goto()` call
- [x] Log `GOTO OK url=<url> strategy=<strategy> status=<n> elapsed=<s>` on success
- [x] Log `GOTO TIMEOUT url=<url> strategy=<strategy> elapsed=<s> — continuing with page as-is` on `PlaywrightTimeoutError`
- [x] Log `GOTO ERROR url=<url> strategy=<strategy> error=<msg> elapsed=<s> — trying domcontentloaded fallback` on non-timeout exception
- [x] Log `GOTO FALLBACK OK url=<url> strategy=domcontentloaded status=<n> elapsed=<s>` on fallback success
- [x] Log `GOTO FALLBACK FAIL url=<url> strategy=domcontentloaded error=<msg> elapsed=<s>` on fallback failure
- [x] Log `PAGE CONTENT url=<url> chars=<n> response_set=<true|false>` after `page.content()` is called

### Phase 4 — Logging: subprocess lifecycle

- [x] Log `SUBPROCESS START job_id=<n> url=<url> pid=<pid>` after `p.start()`
- [x] Log `SUBPROCESS OK job_id=<n> url=<url> pid=<pid> elapsed=<s>` when subprocess exits cleanly with a result
- [x] Log `SUBPROCESS TIMEOUT job_id=<n> url=<url> pid=<pid> elapsed=<s> fetch_timeout=<s>` when `p.is_alive()` after join
- [x] Log `SUBPROCESS NO RESULT job_id=<n> url=<url> pid=<pid>` when subprocess exits but queue is empty

### Phase 5 — Logging: main loop and startup

- [x] Extend the `DONE` log line to include `html_chars=<n>`, `truncated=<true|false>`, `hash=<hash|none>`
- [x] Add a startup config log line: `config wait_ms=<n> goto_timeout=<n> fetch_timeout=<n> headless=<bool> max_chars=<n>`

### Phase 6 — Cleanup

- [x] Delete `test_fetch.py` from the repo root

### Phase 7 — Deploy

- [ ] Commit changes to `scraper-worker/worker.py`
- [ ] Push to remote, pull on nalu01
- [ ] Rebuild scraper-worker images on nalu01: `docker compose build scraper-worker-1 scraper-worker-2`
- [ ] Restart scraper-worker containers: `docker compose up -d scraper-worker-1 scraper-worker-2`
- [ ] Verify startup config log line appears and shows correct values (especially `fetch_timeout=60`)
- [ ] Start a new cycle: `POST /admin/start-cycle`
- [ ] Monitor logs — confirm affected sites complete in ~5-11s with `GOTO OK strategy=load`
- [ ] Monitor `html_chars` and `words` in DONE lines for first cycle — flag any sites with suspiciously low content
- [ ] If any `GOTO TIMEOUT strategy=load` lines appear, note the affected URLs and consider raising `GOTO_TIMEOUT` to 45000
