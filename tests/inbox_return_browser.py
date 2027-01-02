"""Offline Inbox navigation checks with local UI files and invented businesses."""
import os
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

STATIC = Path(__file__).resolve().parents[1] / "static"


def exercise(browser, width, mode):
    page = browser.new_page(viewport={"width": width, "height": 844}, reduced_motion="reduce")
    page.set_default_timeout(4000)
    page.add_init_script("window.WebSocket = class { close() {} };")
    page.on("dialog", lambda dialog: dialog.accept())
    groups = [dict(id=k, name=k, count=6) for k in ("first", "middle", "last")]
    rows = [dict(id=b["id"] + str(i), business=b, business_id=b["id"], from_name="Rae", ts=123,
                 text="Sample question? " * 15, kind="question", items=[], images=[], thread=[], recommended=[],
                 stale=True, stale_reasons=["waiting today"], can_dismiss=True, dismiss_effect="Skip", options=[dict(key="A", label="Yes", send="A")])
            for b in groups for i in range(6)]
    for q in rows:
        q["from"] = "lead"
    fail = True

    def route(r):
        path = urlparse(r.request.url).path
        if path == "/":
            return r.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/") and (STATIC / Path(path).name).is_file():
            return r.fulfill(path=STATIC / Path(path).name)
        if path in ("/api/decisions/answer", "/api/decisions/dismiss"):
            if fail:
                return r.fulfill(status=409, json={"detail": "Try again"})
            rows.remove(next(q for q in rows if q["id"] == r.request.post_data_json["id"]))
        for b in groups:
            b["count"] = sum(q["business_id"] == b["id"] for q in rows)
        data = {"/api/companies": {"view": "simple"}, "/api/decisions": dict(count=len(rows), businesses=groups, questions=rows)}
        r.fulfill(json=data.get(path, {}))

    errors = []
    page.on("pageerror", lambda e: errors.append(e.stack))
    page.route("**/*", route)
    page.goto("http://localhost/")
    page.wait_for_selector("[data-ibtext]")
    if mode == "advanced":
        page.click("#quickSettings")
        page.click("[data-mode=advanced]")
    group = page.locator("[data-ibbiz=middle]")
    box = group.locator("[data-ibtext]").last
    box.fill("My draft")
    top = lambda: group.evaluate("g => g.getBoundingClientRect().top")
    before = top()
    assert before < 0, before
    page.evaluate("() => ibxAnswer(UI.ibx.questions[11], 'A')")
    assert box.input_value() == "My draft" and abs(top() - before) < 2
    fail = False
    rows.pop()
    page.evaluate("() => renderInbox()")
    assert abs(top() - before) < 2
    page.evaluate("() => ibxAnswer(UI.ibx.questions[10], 'A')")
    assert box.evaluate("b => b === document.activeElement") and top() < 0
    for i in range(5):
        group.locator("[data-ibdismiss]" if i else "[data-ibopt]").last.click()
        page.wait_for_function("() => document.activeElement.matches('[data-ibbiz=middle] h3')")
        assert 0 <= top() < 300, top()
    assert group.locator(".empty").is_visible()
    page.evaluate("""() => {
        UI.company = 'middle';
        S.questions = Object.fromEntries(Array.from({length: 12}, (_, i) => ['p'+i, {
          id:'p'+i, text:'Question '.repeat(25), ts:100-i, from_id:'lead', to_id:'human', status:'open'
        }]));
        openQPanel();
        document.activeElement.blur();
        const list = document.querySelector('#qpList');
        list.scrollTop = list.scrollHeight;
    }""")
    assert page.eval_on_selector("#qpList", "l => l.scrollTop") > 0
    page.evaluate("() => answerQuestion('p11', 'A')")
    assert page.eval_on_selector("#qpList", "l => l.scrollTop") == 0
    assert page.evaluate("document.activeElement.id") == "qpTitle"
    assert not errors, errors
    print(width, mode, top())
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME"))
        for size in (360, 1366):
            for view in ("simple", "advanced"):
                exercise(browser, size, view)
        browser.close()
