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
    prompts = []

    def confirm(dialog):
        prompts.append(dialog.message)
        if len(prompts) == 1:
            dialog.dismiss()
        else:
            dialog.accept()
    page.on("dialog", confirm)
    groups = [dict(id=k, name=k, count=6) for k in ("first", "middle", "last")]
    rows = [dict(id=b["id"] + str(i), business=b, business_id=b["id"], from_name="Rae", ts=123,
                 text="Sample question? " * 15, kind="question", items=[], images=[], thread=[], recommended=[],
                 stale=True, stale_reasons=["waiting today"], can_dismiss=True, dismiss_effect="Skip", options=[dict(key="A", label="Yes", send="A")])
            for b in groups for i in range(6)]
    for q in rows:
        q["from"] = "lead"
    rows[0].update(stale=False, can_dismiss=False)
    rows[1].update(stale=False, text="Check this?\n" + "More details. " * 150, dismiss_effect="The action is refused.")
    rows[8].update(stale=False)
    fail = True
    skips = []

    def route(r):
        path = urlparse(r.request.url).path
        if path == "/":
            return r.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/") and (STATIC / Path(path).name).is_file():
            return r.fulfill(path=STATIC / Path(path).name)
        if path in ("/api/decisions/answer", "/api/decisions/dismiss"):
            if path.endswith("/dismiss"):
                skips.append(r.request.post_data_json)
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
    assert not page.locator("[data-ibq=first0] [data-ibdismiss]").count()
    fresh = page.locator("[data-ibq=first1]")
    fresh.locator(".ibmore summary").click()
    assert fresh.get_by_text("The action is refused.", exact=True).is_visible()
    draft = fresh.locator("[data-ibtext]")
    draft.fill("1B")
    saved = lambda: page.evaluate("Drafts.get('q|first|first1|own')")
    fresh.locator("[data-ibdismiss]").click()
    assert not skips and saved() == "1B" and "will not be sent" in prompts[0]
    fresh.locator("[data-ibdismiss]").click()
    page.wait_for_function("!document.querySelector('[data-ibq=first1]').hasAttribute('aria-busy')")
    assert skips == [dict(id="first1", business="first")] and saved() == "1B" and draft.input_value() == "1B"
    assert "The action is refused." in prompts[0] and fresh.is_visible()
    group = page.locator("[data-ibbiz=middle]")
    box = group.locator("[data-ibtext]").last
    box.fill("My draft")
    top = lambda: group.evaluate("g => g.getBoundingClientRect().top")
    pos = lambda: box.evaluate("b => b.getBoundingClientRect().top")
    at = pos()
    groups.insert(0, groups.pop())
    rows.insert(0, dict(rows[-1], id="new", ts=999))
    page.evaluate("() => renderInbox()")
    assert page.locator("[data-ibbiz]").first.get_attribute("data-ibbiz") == groups[1]["id"]
    assert abs(pos() - at) < 2 and box.input_value() == "My draft" and box.evaluate("b => b === document.activeElement")
    groups.append(groups.pop(0))
    rows.pop(0)
    page.evaluate("() => renderInbox()")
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
    fresh.locator("[data-ibdismiss]").click()
    fresh.wait_for(state="detached")
    assert not saved() and skips[-1] == dict(id="first1", business="first")
    page.evaluate("""() => {
        UI.company = 'middle';
        S.questions = Object.fromEntries(Array.from({length: 12}, (_, i) => ['p'+i, {
          id:'p'+i, text:'Question '.repeat(25), ts:100-i, from_id:'lead', to_id:'human', status:'open'
        }]));
        Object.assign(S.questions.p0, {can_dismiss:true, dismiss_effect:"Skip effect"});
        renderQuestions();
        openQPanel();
        document.activeElement.blur();
        const list = document.querySelector('#qpList');
        list.scrollTop = list.scrollHeight;
    }""")
    for surface in ("#qpList", "#questions"):
        assert page.locator(surface + " [data-qskip]").count() == 1
        assert page.locator(surface + " .ibskipNew").evaluate("""el => {
            const s = getComputedStyle(el);
            return s.display === 'flex' && parseFloat(s.borderTopWidth) >= 1 &&
                   parseFloat(s.marginTop) >= 8 && parseFloat(s.paddingTop) >= 8;
        }""")
        assert page.locator(surface + " [data-qid=p0]").get_by_text("Skip effect", exact=True).count() == 1
    assert page.eval_on_selector("#qpList", "l => l.scrollTop") > 0
    page.evaluate("() => answerQuestion('p11', 'A')")
    assert page.eval_on_selector("#qpList", "l => l.scrollTop") == 0
    assert page.evaluate("document.activeElement.id") == "qpTitle"
    assert not errors, errors
    print(width, mode, "passed")
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME"))
        for size in (360, 1366):
            for view in ("simple", "advanced"):
                exercise(browser, size, view)
        browser.close()
