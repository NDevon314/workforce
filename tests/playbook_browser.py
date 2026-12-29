"""Offline Playbook checks with invented data only."""
import os
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

STATIC = Path(__file__).resolve().parents[1] / "static"


def exercise(browser, width):
    page = browser.new_page(viewport={"width": width, "height": 844}, has_touch=width < 760)
    page.set_default_timeout(3500)
    errors, posts = [], []
    page.on("pageerror", lambda err: errors.append(err.stack))
    page.on("dialog", lambda dialog: dialog.accept())
    page.add_init_script("window.WebSocket = class { close() {} };")
    fact = dict(id="fact", topic="this computer", text="Local memory", ts=1, status="active")
    tool = dict(kind="tool", name="Demo <img>", licence="MIT", use="Convert images",
                link="https://example.test/tool", verdict="worked", why="worked on samples")
    rows = [dict(tool, id=str(i)) for i in range(8)]
    rows[1].update(kind="way", name="Image processing", why="Check dimensions")
    rows[2].update(link="javascript:void(0)")
    rows[3].update(link="https://:example@example.test/")

    def route(r):
        path = urlparse(r.request.url).path
        if path == "/":
            return r.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/") and (STATIC / Path(path).name).is_file():
            return r.fulfill(path=STATIC / Path(path).name)
        if path == "/api/found-tools/remove":
            posts.append(r.request.post_data_json)
            if len(posts) == 1:
                return r.fulfill(status=409, json={"detail": "Try again"})
            rows.pop(1)
        data = {"/api/companies": {"view": "advanced"}, "/api/playbook": {"shared": [fact]},
                "/api/found-tools": {"tools": rows}}
        r.fulfill(json=data.get(path, {}))

    page.route("**/*", route)
    page.goto("http://localhost/")
    page.evaluate("() => goView('playbook')")
    page.wait_for_selector("#pbFindings article")
    assert page.locator("#pbFindings article").count() == 6
    assert page.locator("#pbFindings img").count() == 0
    assert page.locator("#pbFindings a").count() == 3
    assert page.get_by_text("Local memory", exact=True).count() == 1
    assert page.get_by_text("About this computer").is_visible()
    assert page.evaluate("document.body.scrollWidth <= innerWidth")
    page.click("[data-more-findings]")
    page.wait_for_function("document.querySelectorAll('#pbFindings article').length === 8")
    remove = page.get_by_role("button", name="Remove Image processing")
    remove.click()
    remove.click()
    page.wait_for_selector("[data-remove-finding='1']", state="detached")
    assert posts == [{"id": "1"}] * 2 and len(rows) == 7
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME"))
        for width in (360, 1366):
            exercise(browser, width)
            print(width, "passed")
        browser.close()
