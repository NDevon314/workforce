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
    errors, calls = [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    rows = [dict(id=str(i), name=n, questions=int(i == 1), paused=i == 2, ultra=True)
            for i, n in enumerate(["Studio", "Lab", "Press"])]

    manager = dict(on=False, busy=False, at=100, report="Two updates", suggestions=[
        dict(id="a", kind="tell", name="Lab", text="Check", why="Sample", message="Review <sample>", button="Tell them"),
        dict(id="b", kind="pause", name="Press", text="Rest", why="Waiting", button="Pause it")],
        did=[dict(id="c", text="Turned Ultra off", at=100, undo=True)])

    def route(r):
        path = urlparse(r.request.url).path
        if path == "/api/drafts":
            return r.fulfill(json={"drafts": {}})
        if path.startswith("/api/manager"):
            if r.request.method == "POST":
                calls.append(path)
                if path == "/api/manager":
                    manager.update(r.request.post_data_json)
                elif path.endswith("/say"):
                    text = r.request.post_data_json["text"]
                    if text == "retry":
                        return r.fulfill(status=400, json={"detail": "Try again"})
                    manager.update(chat=[dict(who="you", text=text), dict(who="manager", text="<sample> answer")])
                    manager["suggestions"].extend(dict(manager["suggestions"][0], id=str(i), chat=True) for i in range(3))
                elif path.endswith("/forget"):
                    manager.update(chat=[])
                elif path.endswith("/run"):
                    manager.update(report="Fresh report")
                elif path.endswith("/undo"):
                    manager.update(did=[])
                else:
                    manager["suggestions"] = [x for x in manager["suggestions"] if x["id"] != path.split("/")[-2]]
            return r.fulfill(json=manager)
        if path == "/":
            return r.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/") and (STATIC / Path(path).name).is_file():
            return r.fulfill(path=STATIC / Path(path).name)
        if path == "/api/activity":
            return r.fulfill(json={"at": 123, "businesses": [
                dict(id="1", name="Lab", staff=[], blocked=[], now={"text": "Editing <proof>"}),
                dict(id="0", name="Studio", staff=[], blocked=[dict(title="Missing file", owner="Alex", reason="Asset")]),
                dict(id="2", name="Press", staff=[], blocked=[], paused=True)]})
        if path == "/api/daily-tokens":
            return r.fulfill(json={"total": 400, "businesses": [{"id": "1", "tokens": 300}]})
        if path == "/api/companies":
            return r.fulfill(json={"companies": rows, "view": "simple"})
        if path == "/api/decisions":
            biz = dict(id="1", name="Lab", count=1)
            question = dict(id="q", business=biz, business_id="1", from_name="Rae", ts=123,
                            text="Sample?", kind="question", items=[], images=[], thread=[], recommended=[], options=[])
            question["from"] = "lead"
            return r.fulfill(json={"questions": [question], "businesses": [biz], "count": 1})
        if r.request.method == "POST" and path != "/api/notifications":
            calls.append(path)
            if path == "/api/companies/1/pause":
                rows[1]["paused"] = True
                return r.fulfill(json=rows[1])
            for c in rows:
                if path == "/api/ultra-off-all":
                    c["ultra"] = False
                elif path == "/api/pause-all" and not c["paused"]:
                    c.update(paused=True, paused_by_all=True)
                elif path == "/api/resume-all" and c.get("paused_by_all"):
                    c.update(paused=False, paused_by_all=False)
            return r.fulfill(json={"companies": rows, "changed": 1, "failed": []})
        r.fulfill(json={})

    page.route("**/*", route)
    page.goto("http://localhost/")
    page.evaluate("async()=>{UI.company='0'; S.settings={claude_plan:{windows:{five_hour:{pct:42,resets_at:Date.now()/1000+600}}}}; await refreshCompanies()}")
    page.click("#allOpen")
    first = page.locator(".allRow").first
    assert "Editing <proof>" in first.inner_text() and "75%" in first.inner_text()
    assert page.locator("#allPanel").evaluate("e=>e.scrollWidth<=e.clientWidth")
    page.evaluate("toast('Could not pause', 'error', true)")
    page.get_by_text("Could not pause", exact=False).first.wait_for()
    assert page.locator("#allNotices .toast").is_visible()
    for key, target in [("paused", "2"), ("stuck", "0"), ("waiting", "1")]:
        page.click(f"[data-filter={key}]")
        visible = page.locator(".allRow:visible")
        assert visible.count() == 1 and visible.get_attribute("data-id") == target
        assert page.locator("[data-bulk=pause]").inner_text() == "Pause all (2)"
        if key == "paused":
            continue
        visible.locator("[data-act=stuck]" if key == "stuck" else "[data-act=staff]").click()
        activity = page.locator("#activityPanel")
        activity.locator("h3").first.wait_for()
        assert activity.locator("select").first.input_value() == target
        assert activity.locator("select").last.input_value() == ("blocked" if key == "stuck" else "")
        if key == "stuck":
            assert "Missing file" in activity.inner_text()
        activity.get_by_text("Back", exact=True).click()
        assert visible.count() == 1 and visible.get_attribute("data-id") == target
    page.click("[data-filter=all]")
    assert page.locator(".allRow:visible").count() == 3
    assert "42%" in page.locator(".allStats").inner_text()
    assert "Review <sample>" in page.locator("#allManager").inner_text()
    box = page.locator(".managerCompose textarea")
    page.route("**/api/manager", lambda r: r.fulfill(status=503), times=1)
    page.click("#allRefresh")
    notice = page.get_by_text("Manager unavailable. Try Refresh.", exact=True)
    notice.wait_for()
    box.fill("Who")
    box.press("Shift+Enter")
    box.press_sequentially("needs me?")
    page.click("#allRefresh")
    page.get_by_text("42%", exact=False).first.wait_for()
    notice.wait_for(state="detached")
    assert box.input_value() == "Who\nneeds me?"
    assert not calls
    box.press("Enter")
    page.get_by_text("<sample> answer", exact=False).first.wait_for()
    assert not box.input_value()
    assert page.locator(".chatActions article").count() == 3
    assert page.locator("#allManager [data-m=do]").count() == 5
    assert calls == ["/api/manager/say"]
    page.once("dialog", lambda d: d.accept())
    page.click("[data-m=forget]")
    page.wait_for_selector(".managerLog:empty", state="attached")
    box.fill("retry")
    page.click("[data-m=say]")
    page.locator("#allManager [role=status]").get_by_text("Try again").wait_for()
    assert box.input_value() == "retry"
    assert calls == ["/api/manager/say", "/api/manager/forget", "/api/manager/say"]
    calls.clear()
    page.click("[data-m=toggle]")
    page.wait_for_selector("[data-m=toggle][aria-checked=true]")
    page.click("[data-m=run]")
    page.get_by_text("Fresh report", exact=False).first.wait_for()
    page.click("[data-m=do][data-key=a]")
    page.click("[data-m=dismiss][data-key=b]")
    page.click("#allManager summary")
    page.click("[data-m=undo]")
    page.wait_for_selector("#allManager details", state="detached")
    assert calls == ["/api/manager", "/api/manager/run", "/api/manager/a/do",
                     "/api/manager/b/dismiss", "/api/manager/c/undo"], calls
    page.route("**/api/daily-tokens", lambda r: r.fulfill(status=503))
    page.click("#allRefresh")
    first.get_by_text("Tokens unavailable", exact=False).first.wait_for()
    first.locator("[data-act=toggle]").click()
    page.wait_for_selector('.allRow[data-id="1"] [data-paused="true"]')
    for action in ["pause", "resume", "off"]:
        page.click(f'[data-bulk="{action}"]')
        page.wait_for_selector(f'[data-bulk="{action}"]:disabled')
    assert [r["paused"] for r in rows] == [False, True, True]
    assert calls[-4:] == ["/api/companies/1/pause", "/api/pause-all", "/api/resume-all", "/api/ultra-off-all"], calls
    first.locator("[data-act=inbox]").click()
    page.wait_for_selector('[data-ibbiz="1"] [data-ibtext]')
    assert not errors, errors
    page.close()
    print(width, "passed")


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROME"))
        for width in (1024, 375, 1366):
            exercise(browser, width)
        browser.close()
