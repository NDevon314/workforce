"""Optional Playwright smoke test. Uses local assets and invented responses only."""
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright

STATIC = Path(__file__).resolve().parents[1] / "static"


def exercise(browser, width):
    page = browser.new_page(viewport={"width": width, "height": 844}, has_touch=width < 760)
    page.set_default_timeout(3000)
    errors = []
    page.on("pageerror", lambda err: errors.append(err.stack))
    page.add_init_script("window.WebSocket = class { close() {} };")
    prefs = {"view": "simple"}
    biz = {"id": "demo", "name": "Example", "count": 1}
    question = {"id": "q", "from_name": "Rae", "from": "lead", "business": biz, "business_id": "demo",
                "ts": 123, "text": "Approve the sample?\nCost $14\n" + "Sample context. " * 120, "kind": "question", "items": [],
                "options": [{"key": "A", "label": "Use the sample"}], "images": [], "thread": [], "recommended": []}

    lesson = {"id": "l", "status": "suggested", "text": "Example lesson", "ts": 123}

    batch = [dict(question, id=f"skip{i}", text=f"Sample {i}?", recommended_answer="A",
                  options=[{"key": "A", "label": "Oak", "send": "A"}]) for i in range(5)]
    batch[-1]["bulk_skip"] = "Needs your input"

    changes = []

    def route(r):
        path = urlparse(r.request.url).path
        if path == "/":
            return r.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/") and (STATIC / Path(path).name).is_file():
            return r.fulfill(path=STATIC / Path(path).name)
        if path in ("/api/questions/q/answer", "/api/decisions/answer"):
            return r.fulfill(json={"ok": True, "receipt": "Sent to Rae <test>"})
        if path == "/api/decisions/history":
            params = parse_qs(urlparse(r.request.url).query)
            assert params["business"] == ["demo"] and params["qid"] == ["q"]
            item = dict(question, status="answered", options=[], answer_left="Exact answer")
            other = dict(item, business_id="other", answer_left="Different business")
            return r.fulfill(json={"questions": [other, item], "count": 2})
        if path == "/api/decisions/accept_recommended":
            assert r.request.post_data_json["ids"] == [q["id"] for q in batch[:4]]
            return r.fulfill(json={"answered": [], "skipped": [
                {"id": q["id"], "business_id": "demo", "reason": f"Reason <{i}>"}
                for i, q in enumerate(batch[:4])]})
        if path == "/api/settings" and r.request.method == "POST":
            assert r.request.headers["x-company"] == "demo"
            changes.append(r.request.post_data_json)
            return r.fulfill(json={"ultra": {"on": changes[-1].get("ultra", True), "auto": changes[-1].get("ultra_auto", False), "resting": False, "why": ""}})
        if path == "/api/directives":
            assert r.request.post_data_json["plan"]
            return r.fulfill(json={"id": "d_sample", "to_id": "demo"})
        if path == "/api/directives/d_sample/tree":
            return r.fulfill(json={"directive": {"text": "Review sample", "to": "Example", "briefs": []},
                                   "totals": {"done": 0, "tasks": 0}, "tasks": []})
        if path == "/api/view":
            prefs.update(r.request.post_data_json)
        data = {"/api/playbook": {"shared": [lesson]}, "/api/guardrails": {"default_globs": [], "allow": [], "auto_allow": [], "pending": [], "rules": [], "severities": []}, "/api/companies": prefs, "/api/decisions": {"count": 1, "questions": [question], "businesses": [biz]}}
        r.fulfill(json=data.get(path, {}))

    page.route("**/*", route)
    page.goto("http://localhost/")
    try:
        page.wait_for_selector("[data-ibtext]")
        assert page.evaluate("""() => {
          const el = document.createElement("div");
          el.innerHTML = inboxHtml({count:2, questions:[], businesses:[
            {name:"Busy",id:"a",count:1},{name:"Quiet",id:"b",count:1,waiting_on_you:true}]});
          return el.firstElementChild.dataset.ibbiz === "b" && el.querySelectorAll(".ibWaiting").length === 1;
        }""")
        nav = "#mnav button:visible" if width < 760 else ".tabs .tab:visible"
        print(width, page.locator(nav).all_inner_texts(), page.evaluate("document.body.scrollWidth"))
        assert page.locator(nav).count() == (4 if width < 760 else 4 + page.locator('[data-view="reports"]').count())
        assert page.locator("#notices #notifyBtn").count() == 1
        assert not page.is_visible(".viewMode")
        assert page.locator("#viewSettings a[href='/setup']").count() == 1
        assert not page.is_visible("[data-ibexplain]")
        page.click("[data-extra]")
        assert page.is_visible("[data-ibexplain]")
        page.click("[data-extra]")
        assert not page.is_visible("#ultraToggle")
        page.evaluate("() => { UI.company='demo'; S.settings.ultra={on:false}; renderSettings(); }")
        page.click("#ultraToggle")
        page.click('#ultraChoice button[value="cancel"]')
        assert not changes
        for mode, label in (("auto", "Ultra: auto"), ("on", "Ultra on")):
            page.click("#ultraToggle")
            page.check(f'#ultraChoice input[value="{mode}"]')
            page.click('#ultraChoice button[value="save"]')
            page.wait_for_function("label => document.querySelector('#ultraToggle').textContent === label", arg=label)
        page.click("#quickSettings")
        page.click("[data-mode=advanced]")
        page.evaluate("""() => {
          S.settings.ultra = {on:true, resting:true, why:"Close to plan limit <example>"};
          renderSettings();
        }""")
        assert page.inner_text("#ultraToggle") == "Ultra (resting)"
        assert "<example>" in page.inner_text("#ultraReason")
        page.evaluate("() => { S.settings.ultra={on:true,resting:false,why:'Local mode'}; renderSettings(); }")
        assert page.inner_text("#ultraToggle") == "Ultra (inactive)"
        assert page.inner_text("#ultraReason") == "Local mode"
        assert page.evaluate("document.body.scrollWidth <= innerWidth")
        page.click("#ultraToggle")
        page.check('#ultraChoice input[value="off"]')
        page.click('#ultraChoice button[value="save"]')
        page.wait_for_selector('#ultraToggle[aria-pressed="false"]')
        assert changes == [{"ultra_auto": True}, {"ultra": True}, {"ultra": False}]
        assert not page.is_visible("#ultraReason")
        page.click("#quickSettings")
        page.click("[data-mode=simple]")
        page.evaluate("""() => {
          S.compute = [{name:"Sample",kind:"local",up:true}];
          renderSettings(); renderStats();
        }""")
        for selector in ("#brainMode", "#newDivision", "#computeStrip", "#stats", "#claudeMeter"):
            assert not page.is_visible(selector), selector
        page.evaluate("""() => {
          S.agents.demo = {stuck:true, name:"Example", status:"idle"};
          S.compute[0].up = false;
          S.settings.claude_daily_token_budget = 100;
          S.settings.claude_usage.tokens = 101;
          renderSettings(); renderStats();
        }""")
        for selector in ("#stats .alert", "#computeStrip .down", "#claudeMeter.alert"):
            assert page.is_visible(selector), selector
        assert "Staff" not in page.inner_text("#stats")
        if width < 760:
            page.tap("#mnav [data-mview=more]")
            page.tap("#mmore [data-mview=feed]")
            assert page.is_visible("#dirText") and page.is_visible("#feed")
        page.fill("#dirText", "Review sample")
        page.check("#dirPlan")
        page.click("#dirSend")
        page.wait_for_selector("#dirReceipt")
        assert "Sent to Example" in page.inner_text("#dirReceipt")
        page.click("#dirProgress")
        page.wait_for_selector(".dtree")
        assert "Review sample" in page.inner_text(".dtree")
        page.click(".dtree [data-close]")
        page.click("#dirDismiss")
        assert not page.is_visible("#dirReceipt")
        if width < 760:
            page.tap("#mnav [data-mview=inbox]")
        assert page.evaluate("document.body.scrollWidth <= innerWidth")
        assert page.is_visible(".priorityLines") and "$14" in page.inner_text(".priorityLines")
        page.fill("[data-ibtext]", "Draft")
        page.click("[data-extra]")
        assert page.is_visible(".cardMeta") and page.is_visible(".ibmore .qbody")
        page.click("#quickSettings")
        page.click("[data-mode=advanced]")
        # Advanced phone layout keeps the compute details behind Status.
        if width <= 760:
            assert page.get_attribute("#phoneStatus", "aria-expanded") == "false"
            assert not page.is_visible("#computeStrip")
            page.tap("#phoneStatus")
            assert page.get_attribute("#phoneStatus", "aria-expanded") == "true"
        assert page.is_visible("#computeStrip .down")
        if width <= 760:
            page.tap("#phoneStatus")
            assert not page.is_visible("#computeStrip")
        assert page.evaluate("document.querySelector('#brainMode button').onclick === null")
        page.click("#quickSettings")
        page.click("[data-mode=simple]")
        assert page.input_value("[data-ibtext]") == "Draft"
        page.evaluate("""() => {
          S.brain = [{id:"f",status:"suggested",text:"Example fact",ts:123}];
          showReviewCount();
          S.tasks.t = {id:'t',status:'blocked',attempts:[],title:'Sample task',waiting_for:'review',
            instructions:'Example brief',updated_ts:123};
          render = renderTasks; renderTasks();
        }""")
        page.evaluate("lesson => { S.shared = [lesson]; showReviewCount(); }", lesson)
        page.click("#reviewNeeds")
        page.click("#needsRows button:last-child")
        page.wait_for_selector("[data-shid=l]")
        page.click("#viewBack")
        page.click("#reviewNeeds")
        page.click("#needsRows button:first-child")
        assert page.is_visible("[data-bf=f]")
        page.click("#viewBack")
        assert page.input_value("[data-ibtext]") == "Draft"
        page.evaluate("() => ibxAnswer(UI.ibx.questions[0], 'A')")
        assert "Example · Sent to Rae <test>" in page.inner_text("#answerReceipt")
        assert "Draft" not in page.inner_text("#answerReceipt")
        page.click("#viewAnswer")
        page.wait_for_selector("#answerContent article")
        record = page.inner_text("#answerContent")
        assert "Exact answer" in record and "Different business" not in record
        page.keyboard.press("Escape")
        page.click("#dismissReceipt")
        assert not page.is_visible("#answerReceipt")
        page.evaluate("() => { UI.company='demo'; return answerQuestion('q', 'A'); }")
        assert "Sent to Rae <test>" in page.inner_text("#answerReceipt")
        assert page.evaluate("document.body.scrollWidth <= innerWidth")
        page.click("#dismissReceipt")
        biz.update(count=5, ready=4)
        page.route("**/api/decisions", lambda r: r.fulfill(json={
            "count": 5, "businesses": [biz], "questions": batch}))
        page.evaluate("renderInbox()")
        page.click("[data-ibbulk]")
        page.click(".ibdlg button.primary")
        page.click("#batchResult summary")
        assert page.locator("#batchResult li").count() == 5
        assert "Reason <3>" in page.inner_text("#batchResult")
        assert "Needs your input" in page.inner_text("#batchResult")
        page.click("#batchResult li:last-child button")
        assert page.evaluate("document.activeElement.dataset.ibq") == "skip4"
        page.click("#batchResult > button")
        assert not page.is_visible("#batchResult")
        page.click("[data-mview=tasks]:visible, [data-view=tasks]:visible")
        assert page.is_visible(".blk") and not page.is_visible(".taskMeta")
        assert not page.is_visible(".routines")
        assert page.locator(".taskNext").bounding_box()["y"] < page.locator(".detailLink").bounding_box()["y"]
        page.click(".detailLink")
        assert page.is_visible(".tcard .tx")
        with page.expect_response("**/api/view"):
            page.click("#quickSettings")
            page.click("[data-mode=advanced]")
        page.reload()
        page.wait_for_load_state("networkidle")
        assert page.get_attribute("[data-mode=advanced]", "aria-pressed") == "true"
        assert not errors, errors
    finally:
        print(errors)
        page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        chromium = pw.chromium.launch()
        for size in (1366, 1024, 375):
            exercise(chromium, size)
        chromium.close()
