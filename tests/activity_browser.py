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
        if path == "/":
            return r.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/") and (STATIC / Path(path).name).is_file():
            return r.fulfill(path=STATIC / Path(path).name)
        if path == "/api/activity":
            calls.append(True)
            agent = dict(id="a", name="Rae <test>", role="Editor", task="Check sample", activity="Reading",
                         state="working", steps=[dict(text="Read the draft", at=95)], queue=["Second task"], pending=1, inbox=0, updated=100, recent=[], tier="demo")
            biz = dict(id="one", name="Studio", staff=[agent], blocked=[], queued=1,
                       now=dict(text="One person working"), done_today=[dict(title="Proof", who="Rae", at=90)])
            return r.fulfill(json=dict(at=100, businesses=[biz, dict(biz, id="two", name="Lab", staff=[], now=dict(state="standstill", text="Waiting for a decision"), done_today=[])]))
        return r.fulfill(json={"view": "simple"} if path == "/api/companies" else {})

    page.route("**/*", route)
    page.goto("http://localhost/")
    assert not calls
    page.click("#allOpen")
    page.wait_for_selector("#allBody .allStats")
    page.click("#showActivity")
    panel = page.locator("#activityPanel")
    panel.locator("details:not(.am-done) summary").click()
    assert panel.locator("h3").first.inner_text() == "Lab"
    assert "Read the draft" in panel.inner_text() and "Proof" not in panel.inner_text()
    panel.locator(".am-done summary").click()
    assert "Proof" in panel.inner_text()
    panel.locator(".am-done summary").click()
    assert "Rae <test>" in panel.inner_text() and "Second task" in panel.inner_text()
    assert panel.evaluate("e => e.scrollWidth <= e.clientWidth")
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_timeout(300)
    assert len(calls) == 3 and panel.locator("details[open]").count() == 1
    panel.locator("input").fill("unknown")
    assert "No matching" in panel.inner_text()
    panel.locator("input").fill("")
    panel.locator("select").first.select_option("two")
    assert "Studio" not in panel.locator(".am-list").inner_text()
    panel.locator("select").first.select_option("one")
    page.evaluate("""() => {
      UI.company = 'two'; UI.ready = true;
      switchCompany = id => { UI.company = id; UI.ready = false;
        setTimeout(() => {S.agents = {a:{}}; UI.ready = true}, 100); };
      selectAgent = id => {window.profileOpened = [UI.company, id]};
    }""")
    panel.locator("details:not(.am-done) summary").click()
    panel.locator("[data-person]").click()
    page.wait_for_function("window.profileOpened?.[1] === 'a'")
    assert page.evaluate("window.profileOpened") == ["one", "a"]
    assert not panel.is_visible()
    print(width, "passed")
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROME"))
        for size in (1366, 360):
            exercise(browser, size)
        browser.close()
