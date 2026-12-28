"""Automatic backups (backup.py): what goes into one, restoring one, and what happens when things go wrong."""
import asyncio
import errno
import json
import os
import shutil
import threading
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from workforce import backup, history, inbox, tables
from workforce.backup import BackupError, Backups
from workforce.companies import Companies
from workforce.server import create_app

from conftest import make_cfg, run

KEY = "sk-ant-api03-" + "a1B2" * 12


def setup(tmp_path, hist=True):
    cfg = make_cfg(tmp_path)
    cfg["workspace_root"] = str(tmp_path / "app" / "ws")
    cfg["config_path"] = str(tmp_path / "config.yaml")
    cfg["history"] = {"enabled": hist, "max_file_mb": 50}
    drive = tmp_path / "drive"
    drive.mkdir()
    return cfg, drive


def write(root, rel, text="x"):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode())
    return p


async def business(cfg, drive, name="Paper Kites"):
    """A running business with staff, a task, a lesson, files and things a backup must never hold."""
    c = Companies(cfg)
    await c.start(load=False)
    made = await c.create(name, kickoff=False)
    await c.set_paused(made["id"], True)
    org = c.get(made["id"])
    boss = org.top_leaders()[0]
    worker = org.hire(kind="worker", tier=cfg["hiring"]["worker_tiers"][0], title="Kite maker", specialty="Kites",
                      parent_id=boss.id, by="human")
    org.assign(by="human", assignee_id=worker.id, title="Cut the sails", instructions="Red and blue.")
    org.lessons.append({"id": "ls_1", "ts": 1.0, "author_id": "human", "topic": "glue", "text": "Let it dry."})
    org.save_state()
    org._dirty = False
    write(org.root, "designs/diamond.md", "A diamond kite.\r\n")
    write(org.root, "notes.txt", "Buy string.\n")
    write(org.root, ".env", f"KEY={KEY}")
    write(org.root, ".workforce/trash/old/meta.json", "{}")
    write(org.root, ".workforce/extra.json", json.dumps({"note": KEY}))
    write(org.root, ".workforce/tables/buyers.json", json.dumps(
        {"name": "Buyers", "columns": [{"id": "c1", "name": "Phone", "private": True}],
         "rows": [{"id": "r1", "values": {"Phone": "555-0100"}}]}))
    b = Backups(c)
    b.configure(on=True, folder=str(drive))
    return c, b, made["id"], org


async def back_up(b):
    b.request(manual=True)
    await b._job


def files_of(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and p.relative_to(root).parts[0] not in (".git", ".workforce")}


def backup_dir(drive, cid):
    return drive / backup.TOP / cid


def everything_in(folder):
    """Every byte a backup folder holds, the zips' members unpacked."""
    out = b""
    for p in folder.rglob("*"):
        if p.suffix == ".zip":
            with zipfile.ZipFile(p) as z:
                out += b"".join(n.encode() + z.read(n) for n in z.namelist())
        elif p.is_file():
            out += p.read_bytes()
    return out


@pytest.mark.parametrize("hist", [True, False])
def test_round_trip(tmp_path, hist):
    if hist and not shutil.which("git"):
        pytest.skip("git isn't installed")
    cfg, drive = setup(tmp_path, hist)

    async def go():
        c, b, cid, org = await business(cfg, drive)
        await back_up(b)
        assert not b.errors
        d = backup_dir(drive, cid)
        assert (d / "files.bundle").exists() == hist
        everything = everything_in(d)
        assert KEY.encode() not in everything and b"555-0100" not in everything and b"trash/" not in everything
        entry = b.view()["found"][0]
        assert entry["name"] == "Paper Kites" and entry["size"] > 0
        before, staff = files_of(org.root), sorted(a.title for a in org.agents.values())
        state_before = (org.root / ".workforce" / "state.json").read_bytes()

        got = await b.restore(entry["key"])
        assert got["name"] == "Paper Kites (restored)" and got["id"] != cid
        new = c.get(got["id"])
        assert new.halted and c.meta[got["id"]]["paused"]
        assert files_of(new.root) == {k: v for k, v in before.items() if k != ".env"}
        assert sorted(a.title for a in new.agents.values()) == staff
        assert [t.title for t in new.tasks.values()] == ["Cut the sails"]
        assert [l["text"] for l in new.lessons] == ["Let it dry."]
        assert (new.root / ".git").is_dir() == hist
        assert files_of(org.root) == before
        assert (org.root / ".workforce" / "state.json").read_bytes() == state_before
        assert not list(c.base.glob(".restore-*"))
        assert "restore_backup" in (new.root / ".workforce" / "audit.jsonl").read_text(encoding="utf-8")
        assert (await b.restore(entry["key"]))["name"] == "Paper Kites (restored) 2"
        await c.stop()

    run(go())


def test_a_restored_copy_has_no_email(tmp_path, monkeypatch):
    cfg, drive = setup(tmp_path)

    async def go():
        c, b, cid, org = await business(cfg, drive)
        inbox.configure(org, imap={"host": "imap.example.com", "user": "kites@example.com"},
                        smtp={"host": "smtp.example.com", "user": "kites@example.com"})
        before = (org.root / ".workforce" / "inbox.json").read_bytes()
        await back_up(b)
        made = await b.restore(b.view()["found"][0]["key"])
        new = c.get(made["id"])
        monkeypatch.setattr(inbox, "read_secrets", lambda: {inbox.imap_secret_name(new): "made-up-password",
                                                            inbox.smtp_secret_name(new): "made-up-password"})
        data = inbox.load(new)
        assert data["imap"] == {} and data["smtp"] == {}
        assert not inbox.imap_ready(new) and not inbox.smtp_ready(new)
        assert b"example.com" not in (new.root / ".workforce" / "inbox.json").read_bytes()
        assert (org.root / ".workforce" / "inbox.json").read_bytes() == before
        await c.stop()

    run(go())


@pytest.mark.parametrize("hist", [True, False])
def test_left_out_files_are_counted(tmp_path, hist):
    if hist and not shutil.which("git"):
        pytest.skip("git isn't installed")
    cfg, drive = setup(tmp_path, hist)
    cfg["history"]["max_file_mb"] = 1

    async def go():
        c, b, cid, org = await business(cfg, drive)
        write(org.root, ".gitignore", "*.raw\n")
        write(org.root, "film.mov", "x" * (2 * 1024 ** 2))
        write(org.root, "shots/one.raw", "12345")
        write(org.root, "node_modules/a/index.raw", "cache")

        def left():
            return next(x for x in b.view()["businesses"] if x["id"] == cid)["left_out"]
        assert left() == {"files": 0, "size": 0}
        await back_up(b)
        assert left() == ({"files": 2, "size": 2 * 1024 ** 2 + 5} if hist else {"files": 0, "size": 0})
        if hist:
            d = backup_dir(drive, cid)
            stamp = (d / "files.bundle").stat().st_mtime_ns
            write(org.root, "shots/two.raw", "1")
            await back_up(b)
            assert left()["files"] == 3 and (d / "files.bundle").stat().st_mtime_ns == stamp
        await c.stop()

    run(go())


def test_nothing_changed_writes_nothing_and_only_seven_are_kept(tmp_path, monkeypatch):
    cfg, drive = setup(tmp_path)

    async def go():
        c, b, cid, org = await business(cfg, drive)
        d = backup_dir(drive, cid)
        d.mkdir(parents=True)
        for day in range(1, 10):
            (d / f"state-2000-01-0{day}.zip").write_bytes(b"old")
        (d / "info.json").write_text(json.dumps({"created": c.meta[cid]["created"]}), encoding="utf-8")
        await back_up(b)
        assert len(list(d.glob("state-*.zip"))) == backup.KEEP
        stamps = {p.name: p.stat().st_mtime_ns for p in d.iterdir()}
        await back_up(b)
        (d / ".tmp-left.bundle").write_bytes(b"half")
        with monkeypatch.context() as m:        # still held by the git that was writing it
            real = Path.unlink
            m.setattr(Path, "unlink", lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError())
                      if self.name == ".tmp-left.bundle" else real(self, *a, **kw))
            await back_up(b)
            assert not b.errors
        await back_up(b)
        assert not (d / ".tmp-left.bundle").exists()
        b.checked.clear()
        b.request()
        await b._job
        assert {p.name: p.stat().st_mtime_ns for p in d.iterdir()} == stamps
        write(org.root, "notes.txt", "Buy more string.\n")
        await back_up(b)
        assert (d / "info.json").stat().st_mtime_ns != stamps["info.json"]
        (org.root / ".workforce" / "state.json").rename(org.root / "state.gone")
        with pytest.raises(BackupError, match="saved state is missing"):
            backup.write_backup(cfg, c.meta[cid], org.root, d)
        await c.stop()

    run(go())


def test_archived_and_reused_id(tmp_path):
    cfg, drive = setup(tmp_path)

    async def go():
        c, b, cid, _ = await business(cfg, drive)
        await c.archive(cid)
        await back_up(b)
        first = backup_dir(drive, cid) / "info.json"
        stamp = first.stat().st_mtime_ns
        await back_up(b)
        assert first.stat().st_mtime_ns == stamp
        await c.delete(cid, "Paper Kites")
        again = await c.create("Paper Kites", kickoff=False)
        assert again["id"] == cid
        await back_up(b)
        assert first.stat().st_mtime_ns == stamp and (backup_dir(drive, f"{cid}-2") / "info.json").exists()
        await c.stop()

    run(go())


@pytest.mark.parametrize("broken", ["zip", "bundle"])
def test_damaged_backup(tmp_path, broken):
    cfg, drive = setup(tmp_path)
    if broken == "bundle" and not shutil.which("git"):
        pytest.skip("git isn't installed")

    async def go():
        c, b, cid, _ = await business(cfg, drive)
        await back_up(b)
        d = backup_dir(drive, cid)
        p = d / "files.bundle" if broken == "bundle" else next(d.glob("state-*.zip"))
        data = p.read_bytes()
        p.write_bytes(data[:len(data) // 2])
        count = len(c.meta)
        with pytest.raises(BackupError, match="damaged"):
            await b.restore(b.view()["found"][0]["key"])
        assert len(c.meta) == count and not list(c.base.glob(".restore-*"))
        await c.stop()

    run(go())


@pytest.mark.parametrize("member", ["files/../../escaped.txt", "/escaped.txt", "files/C:/escaped.txt",
                                    "files\\..\\escaped.txt", "files/.GIT/config", "state/../../escaped.txt", "link"])
def test_unsafe_members(tmp_path, member):
    cfg, drive = setup(tmp_path, hist=False)

    async def go():
        c, b, cid, _ = await business(cfg, drive)
        await back_up(b)
        with zipfile.ZipFile(next(backup_dir(drive, cid).glob("state-*.zip")), "a") as z:
            info = zipfile.ZipInfo("files/link" if member == "link" else "x")
            if member == "link":
                info.external_attr = 0o120777 << 16
            else:
                info.filename = member          # as written, not tidied
            z.writestr(info, "bad")
        with pytest.raises(BackupError, match="unsafe"):
            await b.restore(b.view()["found"][0]["key"])
        assert not list(tmp_path.rglob("escaped.txt")) and not list(c.base.glob(".restore-*"))
        for key in ("../x", str(drive), ""):
            with pytest.raises(BackupError, match="isn't in the backup folder"):
                await b.restore(key)
        await c.stop()

    run(go())


def test_folder_rules_and_missing_folder(tmp_path):
    cfg, drive = setup(tmp_path)

    async def go():
        c, b, cid, org = await business(cfg, drive)
        for bad in (tmp_path / "nowhere", org.root, c.base, backup.ROOT, "relative"):
            with pytest.raises(BackupError):
                b.configure(folder=str(bad))
        shutil.rmtree(drive)
        await back_up(b)
        view = b.view()
        assert not drive.exists() and view["on"] and view["folder"] and view["warning"] == backup.MISSING
        assert b.errors[cid] == backup.MISSING and cid not in b.checked
        drive.mkdir()
        await back_up(b)
        assert not b.errors and backup_dir(drive, cid).is_dir()
        await c.stop()

    run(go())


def test_a_failed_write_keeps_the_previous_backup(tmp_path, monkeypatch):
    cfg, drive = setup(tmp_path)

    async def go():
        c, b, cid, org = await business(cfg, drive)
        await back_up(b)
        d = backup_dir(drive, cid)
        before = {p.name: p.read_bytes() for p in d.iterdir()}
        write(org.root, "notes.txt", "Changed.\n")

        def full(*_a, **_kw):
            raise OSError(errno.ENOSPC, "No space left on device")
        real = zipfile.ZipFile.writestr
        calls = []
        monkeypatch.setattr(zipfile.ZipFile, "writestr",
                            lambda self, *a, **kw: full() if calls.append(1) or len(calls) > 2 else real(self, *a, **kw))
        await back_up(b)
        assert b.errors[cid] == "The backup drive is full."
        assert {p.name: p.read_bytes() for p in d.iterdir()} == before
        await c.stop()

    run(go())


def test_two_runs_at_once(tmp_path, monkeypatch):
    cfg, drive = setup(tmp_path)

    async def go():
        c, b, cid, _ = await business(cfg, drive)
        going, most = [], []
        real = backup.write_backup

        def slow(*a):
            going.append(1)
            most.append(len(going))
            try:
                return real(*a)
            finally:
                going.pop()
        monkeypatch.setattr(backup, "write_backup", slow)
        b.request()
        job = b._job
        b.request(manual=True)
        b.request(manual=True)
        assert b._job is job and b.running
        await job
        assert max(most) == 1 and not b.running
        await c.stop()

    run(go())


def test_quitting_does_not_wait_for_a_backup(tmp_path, monkeypatch):
    cfg, drive = setup(tmp_path)
    release = threading.Event()

    async def go():
        c, b, _, _ = await business(cfg, drive)
        monkeypatch.setattr(backup, "write_backup", lambda *_a: release.wait(30) and None)
        b.request(manual=True)
        await asyncio.sleep(0.2)
        b.stop()
        await c.stop()

    began = time.time()
    run(go())                       # asyncio.run waits for its own threads, not for this one
    release.set()
    assert time.time() - began < 25


@pytest.mark.parametrize("hist,locked", [(True, ".workforce"), (False, ".workforce"), (False, "designs"),
                                          (True, "designs")])
def test_an_unreadable_folder_keeps_the_good_copy(tmp_path, monkeypatch, hist, locked):
    if hist and not shutil.which("git"):
        pytest.skip("git isn't installed")
    cfg, drive = setup(tmp_path, hist)

    async def go():
        c, b, cid, org = await business(cfg, drive)
        await back_up(b)
        d = backup_dir(drive, cid)
        before = {p.name: p.read_bytes() for p in d.iterdir()}
        write(org.root, "notes.txt", "Changed.\n")
        real = os.scandir

        def scandir(path="."):
            if Path(path) == org.root.resolve() / locked:
                raise PermissionError(errno.EACCES, "Access is denied", str(path))
            return real(path)
        with monkeypatch.context() as m:
            m.setattr(os, "scandir", scandir)
            await back_up(b)
        assert "allowed to read" in b.errors[cid]
        assert {p.name: p.read_bytes() for p in d.iterdir()} == before
        await c.stop()

    run(go())


@pytest.mark.parametrize("broken", ["", "{half", "[]", "{}", '{"agents": []}', '{"agents": [{}]}', "task", "question", "feed"])
def test_a_zip_without_a_readable_state_replaces_nothing(tmp_path, monkeypatch, broken):
    cfg, drive = setup(tmp_path)

    async def go():
        c, b, cid, org = await business(cfg, drive)
        await back_up(b)
        d = backup_dir(drive, cid)
        before = {p.name: p.read_bytes() for p in d.iterdir()}
        write(org.root, "notes.txt", "Changed.\n")
        bad = broken
        if broken in ("task", "question", "feed"):          # real staff, one record no business opens with
            saved = json.loads((org.meta / "state.json").read_text(encoding="utf-8"))
            assert backup._state(cfg, json.dumps(saved).encode())
            key = {"task": "tasks", "question": "questions"}.get(broken, broken)
            bad = json.dumps({**saved, key: [{"nonsense": 1}]})
        monkeypatch.setattr(backup, "_state_files", lambda _r: [("state.json", bad.encode())] if bad else [])
        await back_up(b)
        assert "didn't read back" in b.errors[cid]
        assert {p.name: p.read_bytes() for p in d.iterdir()} == before
        await c.stop()

    run(go())


@pytest.mark.parametrize("how", ["started afresh", "rewritten"])
def test_older_zips_stay_restorable_when_the_history_changes(tmp_path, how):
    if not shutil.which("git"):
        pytest.skip("git isn't installed")
    cfg, drive = setup(tmp_path)

    async def go():
        c, b, cid, org = await business(cfg, drive)
        root = org.root.resolve()
        await back_up(b)
        d = backup_dir(drive, cid)

        def age(day):
            next(p for p in d.glob("state-*.zip") if not p.name.startswith("state-2000")).rename(
                d / f"state-2000-01-{day:02}.zip")
        age(1)
        write(root, "notes.txt", "Second.\n")
        await back_up(b)
        assert [p.name for p in d.glob("*.bundle")] == ["files.bundle"]       # the same history grows in place
        age(2)
        if how == "started afresh":
            backup._remove(root / ".git")
        else:
            history._git(root, "commit", "-q", "--amend", "-m", "rewritten")
        write(root, "notes.txt", "Third.\n")
        await back_up(b)
        assert len(list(d.glob("*.bundle"))) == 2
        found = {f["key"].split("/")[1]: f["key"] for f in b.view()["found"] if f["key"].startswith(cid + "/")}
        assert len(found) == 3
        for name, key in found.items():
            made = await b.restore(key)
            want = {"state-2000-01-01.zip": b"Buy string.\n", "state-2000-01-02.zip": b"Second.\n"}.get(name, b"Third.\n")
            assert (c.get(made["id"]).root / "notes.txt").read_bytes() == want

        for day in range(3, 7):            # seven copies: the two old ones are still kept, and so is their bundle
            age(day)
            write(root, "notes.txt", f"Day {day}.\n")
            await back_up(b)
        assert len(list(d.glob("state-*.zip"))) == backup.KEEP and len(list(d.glob("*.bundle"))) == 2
        for day in range(7, 9):             # two more push them out, and their bundle with them
            age(day)
            write(root, "notes.txt", f"Day {day}.\n")
            await back_up(b)
        assert len(list(d.glob("*.bundle"))) == 1
        assert len([f for f in b.view()["found"] if f["key"].startswith(cid + "/")]) == backup.KEEP

        next(d.glob("*.bundle")).unlink()
        assert not [f for f in b.view()["found"] if f["key"].startswith(cid + "/")]
        await c.stop()

    run(go())


@pytest.mark.parametrize("rows", [[{}, {"values": {"Phone": "555-0100"}}], [7, {"values": {"Phone": "555-0100"}}],
                                  [{"values": "555-0100"}, {"Phone": "555-0100"}],
                                  [{"values": {"phone ": "555-0100", "Old phone": "555-0100", "Note": "ok"}}]])
def test_a_damaged_table_never_gives_up_private_cells(rows):
    table = {"name": "Buyers", "columns": [{"name": "Phone", "type": "text", "private": True},
                                           {"name": "Note", "type": "text"}], "rows": rows, "history": "555-0100"}
    out = backup._masked(json.dumps(table).encode())
    assert out is not None and b"555-0100" not in out
    assert tables.normalize(json.loads(out))


@pytest.mark.parametrize("data", [b"", b"[]", b"{half 555-0100", b"\xff555-0100",
                                  b'{"columns": [{"name": "Phone", "private": true}], "rows": 555}',
                                  b'{"name": "Buyers", "columns": 5, "rows": [{"values": {"Phone": "555-0100"}}]}'])
def test_a_file_that_is_no_table_is_left_out(tmp_path, data):
    assert backup._masked(data) is None
    write(tmp_path, ".workforce/state.json", "{}")
    (tmp_path / ".workforce" / "tables").mkdir()
    (tmp_path / ".workforce" / "tables" / "buyers.json").write_bytes(data)
    assert [rel for rel, _ in backup._state_files(tmp_path)] == ["state.json"]


def test_a_key_typed_into_a_work_file_comes_back_unchanged_and_the_owner_is_told(tmp_path):
    cfg, drive = setup(tmp_path)

    async def go():
        c, b, _, org = await business(cfg, drive)
        write(org.root, "setup-notes.md", f"The key is {KEY}\n")
        await back_up(b)
        made = await b.restore(b.view()["found"][0]["key"])
        assert (c.get(made["id"]).root / "setup-notes.md").read_text() == f"The key is {KEY}\n"
        await c.stop()

    run(go())
    for page in ("static/setup.html", "docs/features.md"):
        text = " ".join((backup.ROOT / page).read_text(encoding="utf-8").split())
        assert "typed into a business's own files is copied, so keep the backup folder private" in text


def test_history_with_a_private_file_is_not_bundled(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git isn't installed")
    cfg, drive = setup(tmp_path)

    async def go():
        c, b, cid, org = await business(cfg, drive)
        history._commit(cfg, org.root.resolve(), "first", "Workforce", "")
        history._git(org.root.resolve(), "add", "-f", ".env")
        history._git(org.root.resolve(), "commit", "-q", "-m", "by hand")
        await back_up(b)
        d = backup_dir(drive, cid)
        assert not (d / "files.bundle").exists() and KEY.encode() not in everything_in(d)
        await c.stop()

    run(go())


def test_api(tmp_path):
    cfg, drive = setup(tmp_path)
    with TestClient(create_app(cfg)) as web:
        got = web.get("/api/backups").json()
        assert got["on"] is False and got["folder"] == "" and got["found"] == []
        assert web.post("/api/backups", json={"on": True}).status_code == 400
        assert web.post("/api/backups/now").status_code == 400
        assert web.post("/api/backups", json={"folder": str(tmp_path / "none")}).json()["detail"].startswith("That")
        assert web.post("/api/backups", json={"folder": str(drive)},
                        headers={"origin": "http://other.example"}).status_code == 403
        got = web.post("/api/backups", json={"folder": str(drive), "on": True}).json()
        assert got["on"] and Path(got["folder"]) == drive.resolve()
        assert web.post("/api/backups/now").json()["running"] is True
        for _ in range(400):
            got = web.get("/api/backups").json()
            if not got["running"] and got["found"]:
                break
            time.sleep(0.05)
        assert got["businesses"][0]["last_ts"] and got["businesses"][0]["size"]
        restored = web.post("/api/backups/restore", json={"key": got["found"][0]["key"]}).json()
        assert restored["name"].endswith("(restored)")
        assert web.post("/api/backups/restore", json={"key": "no/such.zip"}).status_code == 400
        assert web.post("/api/backups", json={"on": False}).json()["on"] is False
    assert "backup_settings" in (Path(cfg["workspace_root"]) / ".workforce" / "audit.jsonl").read_text(encoding="utf-8")


def test_weekly_backups_and_how_many_are_kept(tmp_path):
    cfg, drive = setup(tmp_path)

    async def go():
        c, b, cid, org = await business(cfg, drive)
        backup.write_setting(cfg, "every", "week")
        backup.write_setting(cfg, "keep", 3)
        d = backup_dir(drive, cid)
        d.mkdir(parents=True)
        for day in range(1, 6):
            (d / f"state-2000-01-0{day}.zip").write_bytes(b"old")

        async def due(days_ago):
            (d / "info.json").write_text(json.dumps({"created": c.meta[cid]["created"],
                                                     "ts": time.time() - days_ago * backup.DAY}), encoding="utf-8")
            b.checked.clear()
            b.request()
            await b._job

        await due(2)
        assert len(list(d.glob("state-*.zip"))) == 5, "not a week yet"
        await due(8)
        assert len(list(d.glob("state-*.zip"))) == 3
        await c.stop()

    run(go())
