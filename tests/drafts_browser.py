"""Half-typed text comes back after the server is killed and the window is new. A real demo server, invented questions.
WORKFORCE_PYTHON: the Python that has Workforce's packages, when it isn't the one with Playwright."""
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SERVER = '''
import sys
from pathlib import Path
sys.path[:0] = [r"{root}", r"{root}/tests"]
import uvicorn
from conftest import make_cfg
from workforce.models import Question
from workforce.server import create_app
app = create_app(make_cfg(Path(r"{base}")))
org = next(iter(app.state.companies.orgs.values()))
@app.middleware("http")
async def seed(request, go):
    if org.agents and "q_two" not in org.questions:
        lead = org.top_leaders()[0].id
        org.questions.setdefault("q_one", Question("q_one", lead, "human", "Which bell do we sell?"))
        org.questions.setdefault("q_two", Question("q_two", lead, "human",
            "Two things:\\n1. Colour?\\nA) Red (recommended)\\nB) Blue\\n2. Size?\\nA) Small (recommended)\\nB) Large"))
        org.save_state()
    return await go(request)
uvicorn.run(app, port={port}, log_level="error")
'''


class Server:
    def __init__(self, base):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url, self.code = f"http://127.0.0.1:{self.port}/", SERVER.format(root=ROOT.as_posix(), base=Path(base).as_posix(), port=self.port)

    def start(self):
        self.p = subprocess.Popen([os.environ.get("WORKFORCE_PYTHON", sys.executable), "-c", self.code], cwd=ROOT)
        for _ in range(100):
            try:
                return urllib.request.urlopen(self.url, timeout=1).close()
            except OSError:
                time.sleep(0.2)
        raise SystemExit("the demo server didn't start")

    def kill(self):
        self.p.kill()
        self.p.wait()


def window(browser, url, errors):
    page = browser.new_context(viewport={"width": 1280, "height": 900}).new_page()
    page.set_default_timeout(8000)
    page.on("pageerror", lambda e: errors.append(e.stack))
    page.goto(url)
    page.wait_for_function("typeof S !== 'undefined' && Object.keys(S.agents).length > 0")
    if page.locator("body.welcoming").count():
        page.get_by_text("Skip for now").click()
    page.evaluate("goView('inbox')")
    page.locator("[data-ibq=q_one] [data-ibtext]").wait_for()
    return page


def main():
    errors = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as base, sync_playwright() as pw:
        server = Server(base)
        server.start()
        try:
            chrome = {"executable_path": os.environ["CHROME"]} if os.environ.get("CHROME") else {}
            browser = pw.chromium.launch(**chrome)
            page = window(browser, server.url, errors)
            own, pick = "[data-ibq=q_one] [data-ibtext]", "[data-ibq=q_two] input[type=radio][data-ibitem='2'][value=B]"
            page.locator(own).press_sequentially("The brass one, bec")
            print("picks on the second question:", page.locator(pick).count())
            if page.locator(pick).count():
                page.locator(pick).check()
            page.evaluate("""() => { const b = document.querySelector("#dirText"); b.value = "Order more bells"; b.dispatchEvent(new Event("input", {bubbles: true})); }""")
            lead = page.evaluate("Object.values(S.agents)[0].id")
            page.evaluate("id => wfChat.open(id)", lead)
            page.locator("#view-messages textarea").press_sequentially("Did you ask the")
            page.click("#allOpen")
            page.locator(".managerCompose textarea").press_sequentially("Which bell sells")
            page.wait_for_timeout(600)
            server.kill()
            page.context.close()

            server.start()
            page = window(browser, server.url, errors)
            page.wait_for_function("s => document.querySelector(s).value === 'The brass one, bec'", arg=own)
            if page.locator(pick).count():
                assert page.locator(pick).is_checked()
            assert page.evaluate("document.querySelector('#dirText').value") == "Order more bells"
            page.evaluate("id => wfChat.open(id)", lead)
            assert page.locator("#view-messages textarea").input_value() == "Did you ask the"
            page.click("#allOpen")
            page.wait_for_function("document.querySelector('.managerCompose textarea').value === 'Which bell sells'")
            page.click("#allClose")

            page.evaluate("goView('inbox')")
            page.locator(own).fill("")
            page.locator("#dirText").evaluate("b => { b.value = ''; b.dispatchEvent(new Event('input', {bubbles: true})); }")
            page.evaluate("id => wfChat.open(id)", lead)
            page.locator("#view-messages textarea").press("Enter")
            page.wait_for_function("document.querySelector('#view-messages textarea').value === ''")
            page.wait_for_timeout(1200)
            server.kill()
            page.context.close()

            server.start()
            page = window(browser, server.url, errors)
            page.wait_for_timeout(1500)
            assert page.locator(own).input_value() == "" and page.evaluate("document.querySelector('#dirText').value") == ""
            page.evaluate("id => wfChat.open(id)", lead)
            assert page.locator("#view-messages textarea").input_value() == "", "a sent message came back"
            assert not errors, errors
            browser.close()
        finally:
            server.kill()
    print("ok")


if __name__ == "__main__":
    main()
