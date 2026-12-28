"""Optional Settings browser test. All requests are intercepted, including restarts and file moves."""
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from workforce import preferences
from workforce.config import DEFAULTS


def exercise(browser, width):
    page = browser.new_page(viewport={"width": width, "height": 800})
    page.set_default_timeout(4000)
    errors, posts = [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    prefs = preferences.view(DEFAULTS)
    prefs["groups"].append(dict(title="Notifications", items=[dict(label="Quiet from", key="start", kind="time", value="22:00")]))
    store = dict(path="C:/Workforce/Businesses", size_bytes=23e9, free_bytes=78e9,
                 drives=[dict(path="D:/", label="", free_bytes=412e9, total_bytes=1e12)])

    def route(r):
        path = urlparse(r.request.url).path
        if path == "/setup":
            return r.fulfill(path=ROOT / "static/setup.html")
        if path.startswith("/static/"):
            return r.fulfill(path=ROOT / path[1:])
        if r.request.method == "POST":
            data = r.request.post_data_json
            posts.append((path, data))
            if path.endswith("/preferences"):
                if data["key"] == "start" and data["value"] == "00:01":
                    return r.fulfill(status=400, json={"detail": "Time unavailable"})
                for group in prefs["groups"]:
                    for item in group["items"]:
                        if item["key"] == data["key"]:
                            item.update(value=data["value"], waiting=item.get("restart", False))
            elif path.endswith("/check"):
                return r.fulfill(json=dict(ok=data["path"] == "D:/", why="Choose another drive.",
                                           path="D:/Businesses", free_bytes=412e9, needs_bytes=23e9))
            elif path.endswith("/storage"):
                store["move"] = dict(to=data["path"], state="copying", done_bytes=1e9, total_bytes=23e9)
            elif path.endswith("/cancel"):
                store["move"] = None
                return r.fulfill(json={"ok": True})
        if path.endswith("/preferences"):
            return r.fulfill(json=prefs)
        if path.endswith("/storage"):
            return r.fulfill(json=store)
        if path.endswith("/config"):
            return r.fulfill(json={"text": "", "exists": False})
        if path.endswith("/status"):
            return r.fulfill(json={"ollama": [], "comfyui": []})
        return r.fulfill(status=404, json={"detail": "Unavailable in test"})

    page.route("**/*", route)
    page.goto("http://settings.test/setup")
    page.wait_for_selector("#changeFolder")
    page.wait_for_selector(".prefRow")
    titles = page.locator("#prefList h3:has(+ .travelNote)").all_text_contents()
    assert titles == [g["title"] for g in prefs["groups"] if g["title"] not in ("This computer", "Backups")]
    for section in ("#apprSec", "#reachBox"):
        assert page.locator(section + " .travelNote").count() == 1
    assert page.locator(".travelNote").count() == len(titles) + 2
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator(".prefRow select").first.select_option(index=0)
    page.wait_for_function("document.querySelector('#prefNote').textContent === 'Saved'")
    assert posts[-1][1]["value"] == 6
    page.get_by_role("switch", name="Staff may search and read the web").click()
    page.wait_for_selector(".prefRow .warn")
    assert posts[-1][1]["value"] is False
    page.locator('input[type=time]').last.fill("21:45")
    page.locator('input[type=time]').last.blur()
    page.wait_for_function("!document.querySelector('input[type=time]').disabled")
    assert posts[-1][1]["value"] == "21:45"
    page.locator('input[type=time]').last.fill("00:01")
    page.get_by_text("Could not save. Time unavailable").wait_for()
    assert page.locator('input[type=time]').last.input_value() == "21:45"
    page.click("#changeFolder")
    page.get_by_text("Check folder", exact=True).click()
    page.get_by_text("Choose another drive.").wait_for()
    assert "D:/" in page.inner_text("[data-drive]")
    page.click("[data-drive]")
    page.get_by_text("Check folder", exact=True).click()
    page.click("#startCopy")
    page.wait_for_selector("progress")
    assert posts[-1][1] == {"path": "D:/Businesses"}
    page.once("dialog", lambda d: d.accept())
    page.click("#cancelMove")
    page.wait_for_selector("#changeFolder")
    store["move"] = dict(to="D:/Businesses", state="ready")
    page.reload()
    page.once("dialog", lambda d: d.dismiss())
    page.click("#finishMove")
    assert all(path != "/api/restart" for path, _ in posts)
    store["move"] = None
    store["old_copy"] = dict(path="C:/Old copy", size_bytes=None)
    page.reload()
    page.get_by_text("Checking size…", exact=False).wait_for()
    store["old_copy"]["size_bytes"] = 19e9
    page.get_by_text("19 GB", exact=False).wait_for(timeout=8000)
    page.once("dialog", lambda d: d.dismiss())
    page.click("#deleteCopy")
    assert all(not path.endswith("/delete_old") for path, _ in posts)
    page.goto("http://settings.test/setup#agentSetup")
    page.wait_for_selector("#agentSetup")
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME"))
        for width in (360, 1366):
            exercise(browser, width)
            print(width, "passed")
        browser.close()
