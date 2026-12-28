"""One PC, two systems, one businesses folder (and only one of them running at a time)."""
import errno
import json

import pytest
from conftest import make_cfg, run

from workforce import prompts, running, storage_place
from workforce.companies import Companies, CompanyError, newer
from workforce.models import Task
from workforce.org import NEWER, Org


def _cfg(tmp_path, **kw):
    cfg = make_cfg(tmp_path)
    cfg["workspace_root"] = str(tmp_path / "disk" / "company")
    cfg["mock_mode"] = False
    cfg.update(kw)
    return cfg


def test_marker_is_written_with_the_list_of_businesses(tmp_path):
    cfg = _cfg(tmp_path)
    assert storage_place.missing(cfg) == ""                 # the first start, as before
    base = Companies(cfg).base
    assert (base / "companies.json").is_file() and (base / storage_place.MARKER).is_file()


def test_required_place_is_never_made(tmp_path):
    cfg = _cfg(tmp_path, require_existing_place=True)
    base = storage_place.base_of(cfg)
    assert "Nothing was changed" in storage_place.missing(cfg) and not base.exists()
    base.mkdir(parents=True)                                # an empty folder where the drive should be
    assert "they aren't there" in storage_place.missing(cfg) and not list(base.iterdir())
    (base / storage_place.MARKER).write_text("x")
    assert storage_place.missing(cfg) == "" and [p.name for p in base.iterdir()] == [storage_place.MARKER]


def test_an_existing_install_without_the_marker_starts(tmp_path):
    cfg = _cfg(tmp_path)
    storage_place.base_of(cfg).mkdir(parents=True)
    assert storage_place.missing(cfg) == ""


def test_a_read_only_drive_has_its_own_words(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    base = storage_place.base_of(cfg)
    base.mkdir(parents=True)

    def refuse(*a, **k):
        raise OSError(errno.EROFS, "read-only")
    monkeypatch.setattr(storage_place, "open", refuse, raising=False)
    assert storage_place.missing(cfg) == storage_place.READ_ONLY


def test_only_another_system_or_computer_that_never_closed_stops_a_start(tmp_path, monkeypatch):
    monkeypatch.setattr(running, "system", lambda: "Windows")
    monkeypatch.setattr(running, "computer", lambda: "desk")
    assert running.left_open(tmp_path) == ""                 # never opened
    running.mark(tmp_path, True)
    assert running.left_open(tmp_path) == ""                 # a crash or power cut here
    monkeypatch.setattr(running, "system", lambda: "Linux")
    assert running.left_open(tmp_path).startswith("Workforce wasn't closed in Windows. Start Windows,")
    assert "--open-anyway" in str(running.NotClosed(running.left_open(tmp_path)))
    running.mark(tmp_path, False)                            # as if closed cleanly
    assert running.left_open(tmp_path) == ""
    running.mark(tmp_path, True)
    monkeypatch.setattr(running, "computer", lambda: "laptop")
    assert "your computer desk" in running.left_open(tmp_path)


def test_staff_hear_once_that_the_computer_now_runs_the_other_system(tmp_path, monkeypatch):
    monkeypatch.setattr(running, "system", lambda: "Windows")

    async def flow():
        org = Org(make_cfg(tmp_path), root=tmp_path / "ws")
        lead = org.hire(kind="leader", tier="manager", title="Lead", specialty="things", parent_id=None, by="system")
        maker = org.hire(kind="worker", tier="junior", title="Maker", specialty="things", parent_id=lead.id, by="system")
        org.save_state()
        assert prompts.moved_note(org, maker) == ""
        monkeypatch.setattr(running, "system", lambda: "Linux")
        org = Org(make_cfg(tmp_path), root=tmp_path / "ws")
        org.load_state()
        lead, maker = org.agents[lead.id], org.agents[maker.id]
        task = Task(id="t1", title="Sort", instructions="Sort the list", assigned_by=lead.id, assignee_id=maker.id)
        for text in (prompts.worker_task_message(org, maker, task), prompts.claude_code_prompt(org, maker, task, []),
                     prompts.briefing(org, lead, [])):
            assert "This computer now runs Linux. Your earlier work was on Windows" in text
        system = prompts.worker_system(org, maker)
        assert "This computer runs Linux." in system and "now runs" not in system
        assert "This computer runs Linux." in prompts.leader_system(org, lead)
        org.told_system(maker)
        assert "now runs" not in prompts.worker_task_message(org, maker, task)
        assert "now runs" in prompts.briefing(org, lead, [])      # each is told for themselves
        assert system == prompts.worker_system(org, maker)
        org.save_state()                                          # still owed after another restart
        again = Org(make_cfg(tmp_path), root=tmp_path / "ws")
        again.load_state()
        assert prompts.moved_note(again, again.agents[lead.id]) and not prompts.moved_note(again, again.agents[maker.id])
    run(flow())


def test_a_newer_workforces_business_stays_closed_and_untouched(tmp_path):
    async def flow():
        cfg = _cfg(tmp_path, mock_mode=True)
        companies = Companies(cfg)
        await companies.start()
        await companies.create("Second")
        await companies.stop()
        state = companies.base / "demo-second" / ".workforce" / "state.json"
        state.write_text('{"version": 2, "agents": [{"later": 1}]}')
        assert newer(cfg) == ""                        # one of two: Workforce opens
        again = Companies(cfg)
        await again.start()
        with pytest.raises(CompanyError, match="Update this one first"):
            again.get("second")
        assert len(again.orgs) == 1
        await again.stop()
        assert state.read_text() == '{"version": 2, "agents": [{"later": 1}]}'
        first = companies.default_root / ".workforce" / "state.json"
        first.write_text('{"version": 2}')
        assert newer(cfg) == NEWER                     # all of them: it doesn't open
    run(flow())


def test_a_newer_list_of_businesses_is_not_written_over(tmp_path):
    cfg = _cfg(tmp_path)
    base = Companies(cfg).base
    (base / "companies.json").write_text('{"version": 2}')
    assert newer(cfg) == NEWER
    with pytest.raises(CompanyError):
        Companies(cfg)
    assert (base / "companies.json").read_text() == '{"version": 2}'


def test_unknown_fields_at_this_version_are_dropped(tmp_path):
    async def flow():
        org = Org(make_cfg(tmp_path), root=tmp_path / "ws")
        lead = org.hire(kind="leader", tier="manager", title="Lead", specialty="things", parent_id=None, by="system")
        org.tasks["t1"] = Task(id="t1", title="Sort", instructions="Sort", assigned_by=lead.id)
        org.save_state()
        file = org.meta / "state.json"
        data = json.loads(file.read_text(encoding="utf-8"))
        data["agents"][0]["later"] = data["tasks"][0]["later"] = 1
        file.write_text(json.dumps(data), encoding="utf-8")
        again = Org(make_cfg(tmp_path), root=tmp_path / "ws")
        assert again.load_state() and lead.id in again.agents and "t1" in again.tasks
    run(flow())
