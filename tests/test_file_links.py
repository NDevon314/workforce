"""File paths in agents' text become links (app.js findPaths), and the menu they open: the right business, inside its
workspace only, and never starting a file."""
import json
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce import files_api
from workforce.config import ROOT
from workforce.server import create_app

JS = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
LINKS = [
    ("Details: docs/CAD_PRICES_PROPOSAL.md", ["docs/CAD_PRICES_PROPOSAL.md"]),
    ("See storefront/product1/LAUNCH_STEPS.md.", ["storefront/product1/LAUNCH_STEPS.md"]),
    ("(docs/a.md), `docs/b.md`: **docs/c.md** and [plan](docs/d.md)", ["docs/a.md", "docs/b.md", "docs/c.md", "docs/d.md"]),
    ("scripts/run.py:42 and ./art/icon@2x.png?", ["scripts/run.py", "art/icon@2x.png"]),
    ("All in art/cover/, see art/test/*.png", ["art/cover/", "art/test/"]),
    ("`art/My big cover.png` and `python scripts/x.py docs/y.md`", ["art/My big cover.png", "scripts/x.py", "docs/y.md"]),
    ("clips\\raw\\PICT0043.AVI", ["clips/raw/PICT0043.AVI"]),
    # Never part of a web or email address, or of a path somewhere else on the PC.
    ("https://example.com/docs/a.md http://localhost:8000/docs/a.md localhost:8000/x/a.html", []),
    ("[x](https://example.com/a,docs/b.md) www.example.com/docs/a.pdf example.com/docs/a.pdf?f=docs/b.md", []),
    ("<https://example.com/x/a.md> //cdn.example.com/x/a.js me@example.com/docs/a.md 10.0.0.1/x/a.html", []),
    ('C:\\Users\\Some One\\docs\\a.md "C:/Users/Some One/docs/a.md" ~/docs/a.md \\\\server\\my share\\x\\a.md', []),
    # Not files.
    ("before/after, and/or, yes/no. 24/7 $1.50/min 2.05/2.31% w/ audio MP4/MOV/AVI. Canada/U.S. Amazon/Etsy.com", []),
    ("../outside.md docs/../../x.md .workforce/state.json art/.workforce/x.json", []),
]


def _js(code: str):
    if not shutil.which("node"):
        pytest.skip("needs Node.js")
    start, end = JS.index("const FP_EXT"), JS.index("\nfunction md(")
    escaper = next(line for line in JS.splitlines() if line.startswith("const esc = "))
    src = f'const UI = {{ company: "open-biz" }};\n{escaper}\n{JS[start:end]}\nconsole.log(JSON.stringify({code}))'
    r = subprocess.run(["node", "-"], input=src.encode(), capture_output=True, timeout=30)
    assert r.returncode == 0, r.stderr.decode()
    return json.loads(r.stdout)


def test_paths_in_text_are_found_and_web_addresses_are_left_alone():
    got = _js(f"{json.dumps([t for t, _ in LINKS])}.map((t) => {{ const out = []; findPaths(t, (s, p) => {{ out.push(p); return s; }}); return out; }})")
    for (text, want), have in zip(LINKS, got, strict=True):
        assert have == want, text


def test_links_are_escaped_and_carry_their_cards_business():
    html = _js("""mdInline('<img src=x onerror=alert(1)> **docs/a.md** "docs/b&c.md" \\uE0000\\uE001', 'bike"><b')""")
    assert "<img" not in html and "&lt;img" in html
    assert '<b><a href="#" class="fp"' in html and 'data-fp="docs/a.md"' in html and 'data-fp="docs/b&amp;c.md"' in html
    assert html.count('data-fpco="bike&quot;&gt;&lt;b"') == 2 and html.endswith("0")
    assert 'data-fpco="open-biz"' in _js("linkPaths('docs/a.md')")


FULL = [
    ("Watch W:\\Work\\shops\\bike\\clips\\test one.\nAnd W:\\Work\\shops\\bike\\clips\\ride.mp4. Flicker: w:/work/shops/bike/a/b.mp4:12, ok",
     ["clips/ride.mp4", "a/b.mp4"]),
    ('"W:\\Work\\shops\\bike\\My clips\\big ride.mp4" and `W:\\Work\\shops\\bike\\top one.png`, W:\\Work\\shops\\bike\\plan.pdf',
     ["My clips/big ride.mp4", "top one.png", "plan.pdf"]),
    ("(W:\\Work\\shops\\bike\\art\\) then docs/a.md", ["art/", "docs/a.md"]),
    # Another business's folder, one whose name only starts the same, a way out of it, Workforce's own files, a web address.
    ("W:\\Work\\shops\\cafe\\x\\a.md W:\\Work\\shops\\bike-2\\x\\a.md W:\\Work\\shops\\bike\\..\\cafe\\a.md", []),
    ("W:\\Work\\shops\\bike\\.workforce\\state.json W:\\Work\\shops\\bike\\.workforce file:///W:/Work/shops/bike/x/a.md", []),
]


def test_full_paths_in_the_businesss_own_folder_are_links_too():
    def links(text, root):
        html = _js(f"(UI.companies = [{{ id: 'bike', workspace_path: {json.dumps(root)} }}], mdInline({json.dumps(text)}, 'bike'))")
        assert "\ue000" not in html and "\ue001" not in html
        return re.findall(r'data-fp="([^"]*)"', html), html
    for text, want in FULL:
        assert links(text, "W:\\Work\\shops\\bike")[0] == want, text
    got, html = links("See /home/sam/shops/bike/docs/a.md or /home/sam/shops/Bike/docs/b.md", "/home/sam/shops/bike")
    assert got == ["docs/a.md"] and ">docs/a.md</a>" in html and "/home/sam/shops/Bike/docs/b.md" in html
    assert links("W:\\Work\\shops\\bike\\x\\a.md\ndocs/b.md", "")[0] == ["docs/b.md"], "the folder isn't known"


def test_inbox_cards_use_their_own_business():
    card = JS[JS.index("function ibxAsked(e"):JS.index("function inboxHtml(d")]
    assert "gallery(checkin ? checkin.extras : e.images, null, true, e.business_id)" in card and "threadHtml(e, e.business_id)" in card
    assert card.count("e.business_id)}") >= 5 and 'target="_blank"' not in card


@pytest.fixture
def app(tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(files_api.subprocess, "Popen", lambda cmd, *a, **k: opened.append(cmd))
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        c.post("/api/companies", json={"name": "Bike Shop"})
        root = c.app.state.companies.orgs["bike-shop"].root
        (root / "docs").mkdir(exist_ok=True)
        (root / "docs" / "run me.bat").write_text("exit")
        opened.clear()   # anything the new business itself started
        yield c, root, opened


BIKE = {"X-Company": "bike-shop"}


def test_lookup_and_show_in_folder_use_the_business_asked_for(app):
    c, root, opened = app
    path = "docs/run me.bat"
    assert c.get("/api/files/abspath", params={"path": path, "company": "bike-shop"}, headers=BIKE).json() == {
        "path": str((root / path).resolve()), "dir": False}
    assert c.get("/api/files/abspath", params={"path": "docs/"}, headers=BIKE).json()["dir"] is True
    assert c.get("/api/files/abspath", params={"path": path}).status_code == 404, "the other business has no such file"
    assert c.post("/api/files/reveal", json={"path": path}).status_code == 404 and not opened
    assert c.post("/api/files/reveal", json={"path": path}, headers=BIKE).status_code == 200
    assert len(opened) == 1
    if files_api.os.name == "nt":   # selected in Explorer, not started
        assert opened[0] == f'explorer /select,"{(root / path).resolve()}"'


def test_show_in_folder_refuses_paths_outside_and_other_devices(app):
    c, root, opened = app
    for path in ("../demo/PLAYBOOK.md", str(root.parent), ".workforce/state.json"):
        assert c.get("/api/files/abspath", params={"path": path}, headers=BIKE).status_code == 400, path
        assert c.post("/api/files/reveal", json={"path": path}, headers=BIKE).status_code == 400, path
    # A phone through a proxy on this PC (tailscale serve) reaches the server from 127.0.0.1, but isn't this PC.
    body = {"path": "docs"}
    r = c.post("/api/files/reveal", json=body, headers={**BIKE, "X-Forwarded-For": "100.64.0.7"})
    assert r.status_code in (400, 401) and not opened
    assert c.post("/api/files/reveal", json=body, headers=BIKE).status_code == 200 and len(opened) == 1
