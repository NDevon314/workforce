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
        return r.fulfill(json={"view": "simple"} if path == "/api/companies" else {})

    page.route("**/*", route)
    page.goto("http://localhost/")
    assert not calls
    page.evaluate("""() => {
      UI.company="one"; UI.sel="a";
      S.agents.a={id:"a", name:"Sam", title:"Editor", kind:"worker", tier:"junior",status:"acting",
        activity:"Checking draft", current_task_id:"t", last_activity_ts:now(),queue:["n"],task_history:["f"],
        tokens_in:200,tokens_out:20, tasks_done:1,tasks_failed:0,times_stuck:0,steps:1,hired_ts:now()};
      S.directives.d={id:"d",text:"Create a guide"};
      S.tasks={t:{id:"t",title:"Check <draft>",directive_id:"d",assignee_id:"a",status:"in_progress"},
        n:{id:"n",title:"Next sample",status:"queued",assignee_id:"a"},
        f:{id:"f",title:"Draft tk_abc123",status:"done",assignee_id:"a",updated_ts:now(),result:"Saved docs/guide.pdf"}};
      S.logs.a=[{kind:"tool",text:'read_file {"path":"docs/guide.pdf"}',ts:now()}];
      renderDrawer();
    }""")
    panel=page.locator("#drawer")
    for phrase in ("Check <draft>", "Create a guide", "Recent steps", "Next sample", "Finished today", "Message", "Pause"):
        assert phrase.lower() in panel.inner_text().lower(), panel.inner_text()
    for phrase in ("Working", "Reading a document", "1 file mentioned"):
        assert phrase in panel.inner_text()
    assert "guide.pdf" not in panel.inner_text() and "tk_abc123" not in panel.inner_text()
    panel.get_by_text("1 file mentioned", exact=False).first.click()
    assert panel.locator(".staffFile").inner_text() == "guide.pdf"
    assert panel.locator(".staffFile").get_attribute("data-fp") == "docs/guide.pdf"
    assert not panel.locator("[data-act=fire]").is_visible()
    assert panel.locator(".dbody").evaluate("e=>e.scrollWidth<=e.clientWidth")
    panel.locator(".staffMore > summary").click()
    page.evaluate("S.agents.a.activity='Finishing draft';renderDrawer()")
    assert panel.locator("[data-act=fire]").is_visible()
    assert "Tokens used" in panel.inner_text()
    print(width, "passed")
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROME"))
        for size in (1366, 360):
            exercise(browser, size)
        browser.close()
