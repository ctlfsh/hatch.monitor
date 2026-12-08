from proc import classify_outcome, is_browser_error_url, run_in_subprocess
from tests.helpers import exit_silently, put_payload, sleep_forever


def test_large_payload_does_not_hang():
    for n in (10_000, 66_000, 2_000_000):
        res, outcome, _, elapsed = run_in_subprocess(put_payload, (n,), timeout=10)
        assert outcome == "ok"
        assert res is not None and len(str(res["html"])) == n
        assert elapsed < 5


def test_timeout_kills_child():
    res, outcome, _, elapsed = run_in_subprocess(sleep_forever, (), timeout=2)
    assert outcome == "timeout" and res is None and elapsed < 5


def test_no_result():
    _, outcome, _, _ = run_in_subprocess(exit_silently, (), timeout=5)
    assert outcome == "no_result"


def test_classify():
    assert classify_outcome("boom", None, 0, False) == ("boom", None)
    assert classify_outcome(None, 404, 120, False) == ("HTTP 404", None)
    assert classify_outcome(None, 403, 15, False) == ("blocked: HTTP 403", None)
    assert classify_outcome(None, 429, 0, False) == ("blocked: HTTP 429", None)
    error, _ = classify_outcome(None, 200, 0, False)
    assert error is not None and error.startswith("empty page")
    assert classify_outcome(None, None, 300, True) == (None, "load event timed out; content may be partial")
    assert classify_outcome(None, 200, 300, False) == (None, None)


def test_browser_error_url():
    assert is_browser_error_url("chrome-error://chromewebdata/")
    assert is_browser_error_url("about:neterror?e=dnsNotFound")
    assert not is_browser_error_url("https://esc.gov/")
