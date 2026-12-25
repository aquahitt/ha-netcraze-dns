"""Exercise the actual demo locally or against GitHub Pages using Playwright."""

import sys
from pathlib import Path
from urllib.parse import urljoin

from playwright.sync_api import sync_playwright

PUBLIC = "https://aquahitt.github.io/ha-netcraze-dns/"
LOCAL = Path(__file__).resolve().parents[1].joinpath("demo/index.html").as_uri()


def check(browser, url, width):
    page = browser.new_page(viewport={"width": width, "height": 850})
    page.set_default_timeout(5000)
    errors, requests = [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("request", lambda r: requests.append(r.url))
    page.on("response", lambda r: errors.append(r.url) if r.status >= 400 else None)
    page.on(
        "console", lambda msg: errors.append(msg.text) if msg.type == "error" else None
    )
    page.goto(url, timeout=30000)
    assert page.title().startswith("Демо")
    assert page.locator(".grid").evaluate("e => getComputedStyle(e).display") == "grid"
    assert (
        page.locator("#install").get_attribute("href")
        == "https://github.com/aquahitt/ha-netcraze-dns#первый-запуск"
    )
    assert page.locator("input[type=password]").count() == 0
    assert page.input_value("#source") == "manual"
    page.select_option("#source", "public")
    assert "Google" in page.inner_text("#privacy")
    page.fill("#domain", "host.local")
    assert not page.is_visible("#result")
    page.fill("#domain", "example.org")
    page.select_option("#source", "mixed")
    assert "example.org" in page.inner_text("#privacy")
    page.click("[data-case=auth]")
    assert page.inner_text("#status") == "invalid_auth" and not page.is_visible(
        "#apply"
    )
    page.check("#alerts")
    assert "30 мин" in page.inner_text("#notice")
    page.click("#recover")
    assert page.inner_text("#status") == "healthy"
    page.click("#reset")
    assert page.input_value("#source") == "manual"
    page.click("[data-case=history]")
    assert "тайм-аут" in page.inner_text("#history-log").lower()
    page.select_option("#history-type", "policy")
    assert "списк" in page.inner_text("#history-log")
    page.select_option("#history-type", "rollback")
    assert "Откатов подряд" in page.inner_text("#history-log")
    assert page.inner_text("#dns") == "10.0.0.12"
    assert not page.is_visible("#apply") and not page.is_visible("#automatic")
    page.fill("#backup", "10.0.0.21")
    assert "10.0.0.21" in page.inner_text("#history-log")
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    page.click("#reset")
    page.click("[data-case=reserve]")
    page.click("#test-reserve")
    assert page.inner_text("#status") == "healthy" and "404" in page.inner_text(
        "#probe2"
    )
    assert page.inner_text("#dns") == "10.0.0.11" and not page.is_visible("#apply")
    page.select_option("#source", "mixed")
    assert not page.is_visible("#test-reserve")
    page.click("#reset")
    page.click("[data-case=incident]")
    page.check("#alerts")
    assert "10:30" in page.inner_text("#timeline")
    page.fill("#interval", "15")
    page.fill("#threshold", "1")
    assert "09:15" in page.inner_text("#timeline") and "09:30" in page.inner_text(
        "#timeline"
    )
    page.click("#reset")
    for case, status in [
        ("ok", "healthy"),
        ("paused", "rollback_failed"),
        ("down", "no_candidate"),
        ("fail", "proposed"),
    ]:
        page.click("[data-case=" + case + "]")
        assert page.inner_text("#status") == status, errors
        assert not page.is_visible("#apply")
        assert page.is_visible("#automatic") == (case in ("ok", "fail"))
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    page.fill("#domain", "site.example.org")
    page.fill("#backup", "192.168.1.200")
    page.check("#alerts")
    page.fill("#interval", "15")
    page.fill("#threshold", "3")
    assert "30 мин" in page.inner_text("#notice")
    page.click("[data-case=paused]")
    assert "Сразу" in page.inner_text("#notice")
    page.click("[data-case=fail]")
    page.click("#monitor")
    page.click("#apply")
    assert page.locator("#confirm").evaluate("e => document.activeElement === e")
    page.fill("#backup", "192.168.1.201")
    assert not page.is_visible("#confirm")
    page.click("#monitor")
    page.click("#apply")
    page.click("#cancel")
    page.click("#apply")
    page.click("#confirm")
    assert page.inner_text("#dns") == "192.168.1.201"
    assert page.inner_text("#status") == "updated"
    page.click("#again")
    page.click("#automatic")
    assert page.inner_text("#status") == "updated"
    assert "включена" in page.inner_text("#mode")
    page.click("#again")
    for key, bad, good in [
        ("domain", "https://bad.test", "home.example.org"),
        ("current", "256.0.0.0", "10.0.0.1"),
        ("backup", "10.0.0.1", "10.0.0.2"),
        ("interval", "4", "5"),
        ("threshold", "11", "2"),
    ]:
        page.fill("#" + key, bad)
        assert not page.is_visible("#result") and page.is_visible("#error")
        page.fill("#" + key, good)
        assert page.is_visible("#result")
    page.click("#reset")
    assert page.inner_text("#status") == "healthy"
    assert page.input_value("#history-type") == "timeout"
    assert not page.is_checked("#alerts")
    assert page.url == url
    allowed = {
        url,
        urljoin(url, "demo.css"),
        urljoin(url, "demo.js"),
        urljoin(url, "mark.svg"),
    }
    assert set(requests) <= allowed, requests
    assert not errors, errors
    print(url, width, "OK", len(requests), "requests")
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for width in (360, 1280):
            check(browser, PUBLIC if "--public" in sys.argv else LOCAL, width)
        browser.close()
