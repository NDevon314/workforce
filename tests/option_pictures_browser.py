"""Pictures on a question's options open large, and never choose the option. Local UI files and invented businesses."""
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

STATIC = Path(__file__).resolve().parents[1] / "static"
PICTURE = ('<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="800"><rect width="1200" height="800" fill="#37c"/>'
           '<circle cx="600" cy="400" r="260" fill="#fc5"/></svg>')
SKETCH = [["rect", 10, 10, 80, 30], ["text", 50, 50, "Big kite"]]


def exercise(browser, width, shots):
    page = browser.new_page(viewport={"width": width, "height": 844}, reduced_motion="reduce")
    page.set_default_timeout(4000)
    page.add_init_script("window.WebSocket = class { close() {} };")
    answers = []

    def card(key, **kw):
        return dict(choice=f"Kite {key}", leads_to="We sew one this week.", image="", sketch=[], **kw)
    options = [dict(key=k, label=f"Kite {k}", send=k, recommended=k == "A") for k in "ABC"]
    cards = [dict(card("A"), image="kites/red.png"), dict(card("B"), image="kites/blue.png"), dict(card("C"), sketch=SKETCH)]
    base = dict(business=dict(id="kites", name="Kite Shop"), business_id="kites", from_name="Rae", ts=123, kind="question", thread=[],
                recommended=[], can_dismiss=True, dismiss_effect="Skip", images=["kites/red.png", "kites/blue.png"])
    one = dict(base, id="one", text="Which kite?", items=[], options=options,
               checkin_cards=[dict(title="Which kite do we sew?", found="Three sell well.", options=cards)])
    two = dict(base, id="two", text="Which kites?", options=[], items=[dict(n=str(n), title="Kite", options=options) for n in (1, 2)],
               checkin_cards=[dict(title=f"Kite {n}", found="Three sell well.", options=cards) for n in (1, 2)])
    for q in (one, two):
        q["from"] = "lead"

    def route(r):
        path = urlparse(r.request.url).path
        if path == "/":
            return r.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/") and (STATIC / Path(path).name).is_file():
            return r.fulfill(path=STATIC / Path(path).name)
        if r.request.resource_type == "image":
            return r.fulfill(body=PICTURE, content_type="image/svg+xml")
        if path.startswith("/api/decisions/"):
            answers.append(path)
        data = {"/api/companies": {"view": "simple"}, "/api/decisions": dict(
            count=2, businesses=[dict(id="kites", name="Kite Shop", count=2)], questions=[one, two])}
        r.fulfill(json=data.get(path, {}))

    errors = []
    page.on("pageerror", lambda e: errors.append(e.stack))
    page.route("**/*", route)
    page.goto("http://localhost/")
    grids = page.locator(".icgrid")
    grids.first.wait_for()
    assert grids.count() == 3
    box, cap = page.locator("#lightbox"), page.locator("#lbCap")
    if shots:
        grids.first.scroll_into_view_if_needed()
        page.screenshot(path=f"{shots}/options-{width}.png")
    grids.first.locator("button.icoption img").nth(1).click()      # this card answers at once when it's pressed
    assert box.is_visible() and "Kite B" in cap.inner_text() and "2 / 2" in cap.inner_text()
    if shots:
        page.wait_for_timeout(300)
        page.screenshot(path=f"{shots}/large-{width}.png")
    page.keyboard.press("Escape")
    assert box.is_hidden()
    grids.nth(2).locator(".icbig").first.click()
    assert box.is_visible() and "Kite A" in cap.inner_text()
    page.keyboard.press("Escape")
    grids.nth(1).locator("label.icoption img").first.click()
    page.keyboard.press("Escape")
    assert page.locator(".icgrid input:checked").count() == 0, "looking isn't choosing"
    grids.first.locator(".icsketch").click()
    big = page.locator("dialog.sketchBig")
    assert big.is_visible() and "Kite C" in big.inner_text()
    assert big.locator("svg").bounding_box()["width"] > min(700, width * .75)
    if shots:
        page.screenshot(path=f"{shots}/sketch-{width}.png")
    page.keyboard.press("Escape")
    big.wait_for(state="detached")
    assert not answers, f"no option was sent: {answers}"
    grids.nth(1).locator(".icname").first.click()
    assert page.locator(".icgrid input:checked").count() == 1, "the rest of the card still chooses"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    shots = sys.argv[1] if len(sys.argv) > 1 else ""
    with sync_playwright() as pw:
        b = pw.chromium.launch(executable_path=os.environ.get("CHROME") or None)
        for w in (390, 1280):
            exercise(b, w, shots)
        b.close()
    print("ok")
