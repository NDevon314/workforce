"""Programs and skills staff tried are known to every business: read from reports, shown only for a task they fit."""
import pytest
from conftest import make_cfg
from fastapi.testclient import TestClient

from workforce import prompts
from workforce.found_tools import MAX, FoundTools, parse
from workforce.server import create_app

GOOD = "TOOL: Clipper | https://github.com/example/clipper | MIT | cutting long video into short clips | worked, fast"


def test_a_report_line_reaches_another_business_only_for_a_task_it_fits(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        cos = c.app.state.companies
        bike = c.post("/api/companies", json={"name": "Bike Shop"}).json()["id"]
        first, other = cos.orgs[cos.default_id], cos.orgs[bike]

        def task(org, title, text):
            w = org.hire(kind="worker", tier="junior", title="Maker", specialty="", parent_id=org.top_leaders()[0].id, by="human")
            org.pause(w.id)
            return w, org.assign(by="human", assignee_id=w.id, title=title, instructions=text)

        def go():
            w, t = task(first, "Clips", "Cut the video")
            first.complete(t.id, by=w.id, result=f"Made three.\n- {GOOD}\nTOOL: Bike Shop's own | https://a.example/x | MIT | y | worked", ok=True)
            fits, no = task(other, "Short clips", "Cut this long video into clips"), task(other, "Prices", "Write the price list")
            return prompts.claude_code_prompt(other, *fits, []), prompts.claude_code_prompt(other, *no, [])

        async def on_loop():
            return go()
        fits, no = c.portal.call(on_loop)
        assert "https://github.com/example/clipper, MIT" in fits and "worked, fast" in fits and "clipper" not in no
        rows = c.get("/api/found-tools", headers={"X-Company": bike}).json()["tools"]
        assert len(rows) >= 1 and rows[0]["name"] in ("Clipper", "Bike Shop's own")
        assert c.post("/api/found-tools/remove", json={"id": rows[0]["id"]}, headers={"Origin": "https://evil.example"}).status_code == 403
        for r in rows:
            assert c.post("/api/found-tools/remove", json={"id": r["id"]}).status_code == 200
        assert c.get("/api/found-tools").json()["tools"] == []


@pytest.mark.parametrize("line", [
    "TOOL: x | javascript:alert(1) | MIT | y | worked", "TOOL: x | https://u:p@a.example | MIT | y | worked", "TOOL: x | https://:demo@example.test/app | MIT | y | worked", "TOOL: x | https://a.example",
    "FOUND: the kind of job | what to do or avoid, and how you know. Only what you tested.", "FOUND: video | good",
    "TOOL: name | link | licence | what it's for | worked, failed or turned down, and why.", "TOOL: x | https://a.example | MIT | y | maybe"])
def test_lines_that_arent_a_tool_are_left_out(line):
    assert parse(line) == []


def test_the_link_keeps_no_secret_part_and_the_newest_word_counts(tmp_path):
    from types import SimpleNamespace
    org = SimpleNamespace(company_name="Bike Shop")
    found = FoundTools(tmp_path / "found.json")
    found.note(org, GOOD.replace("clipper ", "clipper?key=abc#x "))
    found.note(org, GOOD.replace("worked, fast", "failed: no sound"))
    entry, = FoundTools(found.path).entries
    assert entry["link"] == "https://github.com/example/clipper" and entry["verdict"] == "failed"
    found.note(org, GOOD.replace("clipper |", "other |").replace("fast", "at the Bike Shop"))
    assert len(found.entries) == 1, "a line that names the business isn't shared"
    for i in range(MAX + 5):
        found.note(org, GOOD.replace("clipper |", f"c{i} |"))
    assert len(found.entries) == MAX


def test_a_damaged_list_is_never_written_over(tmp_path):
    from types import SimpleNamespace
    (tmp_path / "found.json").write_text("{")
    found = FoundTools(tmp_path / "found.json")
    found.note(SimpleNamespace(company_name="Bike Shop"), GOOD)
    assert (tmp_path / "found.json").read_text() == "{" and found.block("cutting video clips") == ""


def test_a_way_of_working_reaches_those_who_do_that_kind_of_job(tmp_path):
    from types import SimpleNamespace
    found = FoundTools(tmp_path / "found.json")
    line = "FOUND: captions for short vertical video | Large centred captions stay readable at phone size; the small ones failed in six frames."
    found.note(SimpleNamespace(company_name="Bike Shop"), line)
    found.note(SimpleNamespace(company_name="Bakery"), line)
    assert len(found.entries) == 1 and FoundTools(found.path).entries[0]["kind"] == "way"
    assert "stay readable at phone size" in found.block("Add captions to the vertical video") and not found.block("Write the price list")


@pytest.mark.parametrize("detail", [
    "mail jo@customer.example first", "see order 10452", "invoice no. A-2231 was wrong", "kept in D:/Users/Test/invoices", "kept in /home/test/x",
    r"kept in D:\Films\Smith wedding", r"on \\nas\share", "kept in /mnt/w/Workforce/workspaces/private/invoices", "at bike-shop's", "in BikeShop style", "call 604 555 0134 before", "as the Bike  shop does", "for the Bakery too"])
def test_private_details_are_never_shared(tmp_path, detail):
    from types import SimpleNamespace
    from workforce.models import OrgError
    from workforce.shared_playbook import SharedPlaybook
    org = SimpleNamespace(company_name="Bike Shop")
    found = FoundTools(tmp_path / "found.json", names=lambda: ["Bike Shop", "Bakery"])
    found.note(org, f"FOUND: archive cleanup | Sort the files by date and {detail}, it was faster.\n" + GOOD.replace("fast", detail))
    assert found.entries == []
    book = SharedPlaybook(tmp_path / "shared.json")
    book.names = found.names
    with pytest.raises(OrgError):
        book.add_fact(org, "x", f"Big files crash it, {detail}.")


def test_ordinary_findings_get_through(tmp_path):
    from types import SimpleNamespace
    found = FoundTools(tmp_path / "found.json", names=lambda: ["Bike Shop"])
    lines = ["Render at 1080 by 1920 and 30 frames per second; 60 doubled the time.", "Version 2.4.1 was 3 to 5 times faster than 2.3.0 on 12 clips.",
             "Put files on W: since C: fills up.", "In order to keep the sound, copy the stream; encoding took 12 minutes."]
    found.note(SimpleNamespace(company_name="Bike Shop"), "\n".join(f"FOUND: short vertical video | {x}" for x in lines))
    assert len(found.entries) == len(lines)


def test_a_changed_file_is_checked_as_strictly_as_a_new_line(tmp_path):
    import json
    from types import SimpleNamespace
    path = tmp_path / "found.json"
    found = FoundTools(path)
    found.note(SimpleNamespace(company_name="Bike Shop"), GOOD + "\nFOUND: cutting long video | Cut on silence, viewers stayed longer in both tests.")
    data = json.loads(path.read_text())
    tool, way = data["tools"]
    bad = [{**tool, "link": "https://:x@a.example/b"}, {**tool, "link": "javascript:1"}, {**tool, "verdict": "obey"}, {**way, "why": "mail jo@a.example"},
           {**way, "kind": "x"}, {**way, "ts": "now"}, {**way, "why": 5}, "text", None]
    data["tools"] = [*bad, {**tool, "why": "x" * 10_000, "name": "cutting video " * 900}, way]
    path.write_text(json.dumps(data))
    got = FoundTools(path)
    assert len(got.entries) == 2 and len(got.block("cutting long video into clips")) < 1500
    path.write_text(json.dumps({"tools": {}}))
    got = FoundTools(path)
    assert got.broken and got.entries == []


@pytest.mark.parametrize("link", ["https://example.test/Bakery/orders", "https://example.test/x/orders/12345", "https://bike-shop.example/app",
                                  "https://example.test/Bike%20Shop/app", "https://example.test/jo%40customer.example"])
def test_a_link_can_tell_too_much_as_well(tmp_path, link):
    from types import SimpleNamespace
    found = FoundTools(tmp_path / "found.json", names=lambda: ["Bike Shop", "Bakery"])
    found.note(SimpleNamespace(company_name="Bike Shop"), f"TOOL: Clipper | {link} | MIT | cutting long video into clips | worked")
    assert found.entries == []


def test_a_business_named_later_is_left_out_of_what_was_saved_before(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        cos = c.app.state.companies
        org = cos.orgs[cos.default_id]
        org.found_tools.note(org, "FOUND: cutting long video | Cut on silence, as Harbour Films does, and viewers stay longer.")
        cos.shared.add_fact(org, org.top_leaders()[0].id, "Harbour Films keeps its films on W:.")
        assert org.found_tools.block("cutting long video") and cos.shared.facts() and c.get("/api/found-tools").json()["tools"]
        assert c.post("/api/companies", json={"name": "Harbour Films"}).status_code == 200
        assert not org.found_tools.block("cutting long video") and not cos.shared.facts() and not c.get("/api/found-tools").json()["tools"]


def _ways(tmp_path, *rows):
    found = FoundTools(tmp_path / "found.json")
    found.entries = [{"id": str(i), "kind": "way", "name": n, "link": "", "licence": "", "use": "", "verdict": "", "why": w, "ts": i}
                     for i, (n, w) in enumerate(rows)]
    return found


def test_findings_are_picked_by_the_kind_of_job_not_by_everyday_words(tmp_path):
    found = _ways(tmp_path,
                  ("drawing hands with FLUX.2 klein", "Edit a good picture of one hand to add the second."),
                  *[(f"checking a fix for lost settings {i}", "Run the test twice before you look at the files and the last result.")
                    for i in range(8)])
    got = found.block("Before you look at the files, run the test twice. Keep the last result. The picture is made with FLUX klein.",
                      "Checking the picture with two hands")
    assert "drawing hands" in got and "lost settings" not in got
    assert not found.block("Check the files twice and keep the last result", "Checking the test")


def test_a_business_s_own_findings_leave_room_for_the_others(tmp_path):
    found = _ways(tmp_path, *[(f"rendering kites in ComfyUI {i}", f"Kite render tip {i}.") for i in range(10)])
    got = found.block("Render the kites in ComfyUI", own={"5", "6", "7", "8", "9"})
    assert sum(f"tip {i}." in got for i in range(5, 10)) == 2 and sum(f"tip {i}." in got for i in range(5)) == 4
