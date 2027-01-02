"""Run against local static files and synthetic companies only."""
import os
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

STATIC = Path(__file__).resolve().parents[1] / "static"


def exercise(browser, width):
    page = browser.new_page(viewport={"width": width, "height": 800})
    page.set_default_timeout(3500)
    page.add_init_script("window.WebSocket = class { close() {} };")
    calls = []

    def route(r):
        path = urlparse(r.request.url).path
        if path == "/api/daily-tokens":
            calls.append(1)
            task = dict(title="Check <draft>", people=["Sam"], tokens=9225000, possible_review=True, references_other=True,
                        counts=dict(steps=118, commands=14, repeat_commands=3, reads=1, characters=3400))
            return r.fulfill(json=dict(total=12300000, businesses=[
                dict(name="Orange", tokens=9225000, tasks=[task]), dict(name="Blue", tokens=3075000, tasks=[])]))
        if path == "/":
            return r.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/") and (STATIC / Path(path).name).is_file():
            return r.fulfill(path=STATIC / Path(path).name)
        return r.fulfill(json={"view": "simple"} if path == "/api/companies" else {})

    page.route("**/*", route)
    page.goto("http://localhost/")
    assert not calls
    page.evaluate("document.body.classList.add('simple')")
    page.click("#allOpen")
    page.wait_for_selector("#allBody .allStats")
    page.locator("#showTokens").click()
    panel = page.locator("#tokenPanel")
    panel.get_by_text("Possible review", exact=False).first.wait_for()
    assert "75%" in panel.inner_text() and "Check <draft>" in panel.inner_text()
    assert "12.3M tokens today" in panel.inner_text()
    assert "Sam \xb7 Possible review of a teammate's work" in panel.inner_text()
    assert "118 steps, 14 commands (3 repeated), 1 file read, 3.4K output characters" in panel.inner_text()
    assert panel.evaluate("e=>e.scrollWidth<=e.clientWidth")
    assert calls == [1, 1]
    panel.get_by_text("Close").click()
    page.click("#allClose")
    page.evaluate("document.body.classList.remove('simple')")
    page.click("#allOpen")
    page.wait_for_selector("#allBody .allStats")
    page.locator("#showTokens").click()
    panel.get_by_text("Possible review", exact=False).first.wait_for()
    assert calls == [1] * 4
    print(width, "passed")
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROME"))
        for size in (1366, 360):
            exercise(browser, size)
        browser.close()
