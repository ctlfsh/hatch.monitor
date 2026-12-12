from proc import classify_outcome, clean_final_url, is_browser_error_url, no_website_error, run_in_subprocess, should_try_www, www_url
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


def test_www_url():
    assert www_url("https://example.gov") == "https://www.example.gov"
    assert www_url("https://example.gov/a?b=1") == "https://www.example.gov/a?b=1"
    assert www_url("https://www.example.gov") is None
    assert www_url("ftp://example.gov") is None
    assert www_url("example.gov") is None


def test_should_try_www():
    assert should_try_www("NavigationError: Page.goto: net::ERR_NAME_NOT_RESOLVED at https://pci.gov/", None)
    assert should_try_www("Page.goto: net::ERR_CERT_COMMON_NAME_INVALID at https://wapa.gov/", None)
    assert should_try_www("fetch timed out after 60s", None)
    assert not should_try_www("HTTP 403", 403)
    assert not should_try_www("HTTP 404", 404)
    assert not should_try_www(None, None)


def test_no_website_error():
    dns = "Page.goto: net::ERR_NAME_NOT_RESOLVED at https://pci.gov/"
    www_dns = "Page.goto: net::ERR_NAME_NOT_RESOLVED at https://www.pci.gov/"
    assert no_website_error(dns, www_dns, "pci.gov") == "no website: neither pci.gov nor www.pci.gov resolves"
    assert no_website_error(dns, "fetch timed out after 60s", "pci.gov") is None
    assert no_website_error("Page.goto: net::ERR_CERT_COMMON_NAME_INVALID", www_dns, "pci.gov") is None


def test_clean_final_url():
    assert clean_final_url("https://home.treasury.gov/") == "https://home.treasury.gov/"
    assert clean_final_url("about:blank") is None
    assert len(clean_final_url("https://x.gov/?t=" + "a" * 5000) or "") == 2000
