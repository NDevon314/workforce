"""Optional Playwright smoke test. Uses local assets and invented responses only."""
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

STATIC = Path(__file__).resolve().parents[1] / "static"


def exercise(browser, width):
    page = browser.new_page(viewport={"width": width, "height": 844}, has_touch=width < 760)
    page.set_default_timeout(3000)
    errors = []
    page.on("pageerror", lambda err: errors.append(err.stack))
    page.add_init_script("window.WebSocket = class { close() {} };")
    history = {"on": True, "now": "current", "versions": [
        {"id": "abcd", "title": "Draft <old>", "ts": 100, "by": "Rae", "task_id": "T1"}]}
    attempts = []

    def route(r):
        path = urlparse(r.request.url).path
        if path == "/":
            return r.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/") and (STATIC / Path(path).name).is_file():
            return r.fulfill(path=STATIC / Path(path).name)
        if path == "/api/history/restore":
            attempts.append(r.request.post_data_json)
            return r.fulfill(status=400, json={"detail": "Changed since you looked."})
        if path == "/api/history/file":
            return r.fulfill(body="<b>Earlier contents</b>")
        if path == "/api/file":
            return r.fulfill(body="Current contents")
        responses = {"/api/companies": {"view": "advanced"}, "/api/files": [],
                     "/api/history": history}
        r.fulfill(json=responses.get(path, {}))

    page.route("**/*", route)
    page.goto("http://localhost/")
    page.evaluate("() => { UI.filePreview='sample.txt'; goView('files'); }")
    page.click("[data-fx=history]")
    page.click("#versionList button")
    page.wait_for_selector("#versionPreview pre")
    assert "T1" in page.inner_text("#versionList")
    assert "<b>Earlier contents</b>" in page.inner_text("#versionPreview pre")
    assert page.evaluate("document.body.scrollWidth <= innerWidth")
    page.once("dialog", lambda d: d.dismiss())
    page.click("#versionPreview button")
    assert not attempts
    page.once("dialog", lambda d: d.accept())
    page.click("#versionPreview button")
    page.wait_for_selector("#versionPreview p[role=status]:visible")
    assert "Changed since" in page.inner_text("#versionPreview")
    assert attempts == [{"id": "abcd", "path": "sample.txt", "now": "current"}]
    page.keyboard.press("Escape")
    history.update(on=False, reason="History disabled.")
    page.click("[data-fx=history]")
    page.wait_for_selector("#versionList:has-text('History disabled.')")
    assert not page.locator("#versionPreview button").count()
    assert not errors, errors
    print(width, "passed")
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        chromium = pw.chromium.launch()
        for size in (1440, 390):
            exercise(chromium, size)
        chromium.close()
