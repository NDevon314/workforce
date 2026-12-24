"""Each business's own git history (history.py), with a real git."""
import fnmatch
import os
import shutil
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from workforce import history, prompts
from workforce.org import Org
from workforce.templates import SECRET_FILE

from conftest import make_cfg, run

pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="git isn't installed")


def git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True).stdout


def make_org(tmp_path, root=None, **settings):
    cfg = make_cfg(tmp_path)
    cfg["history"] = {"enabled": True, "max_file_mb": 50, **settings}
    return Org(cfg, root=root)


def write(root, rel, text="x"):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode())
    return p


def saved(org):
    return git(org.root, "ls-tree", "-r", "--name-only", "HEAD").split()


def alerts(org):
    return [f.text for f in org.feed if f.kind == "alert"]


def test_versions_and_authors(tmp_path):
    org = make_org(tmp_path)

    async def go():
        await org.start(load=False, halted=True)
        boss = org.top_leaders()[0]
        for title in ("Write the menu", "Price the menu"):
            t = org.assign(by="human", assignee_id=boss.id, title=title, instructions="Do it.")
            write(org.root, "menu.md", title)
            org.complete(t.id, by=boss.id, result="ok", ok=True)
            await history.asyncio.wait(list(org.history_jobs))
        await org.stop()
        assert prompts.HISTORY_NOTE in prompts.claude_code_prompt(org, boss, t, [])
        assert prompts.HISTORY_NOTE in prompts.worker_system(org, boss)
        return boss, t

    boss, last = run(go())
    versions = history.log(org)
    assert [v["title"] for v in versions] == ["Price the menu", "Write the menu", "First saved version"]
    assert versions[0]["by"] == boss.name and versions[0]["task_id"] == last.id
    assert versions[-1]["by"] == "Workforce" and versions[-1]["task_id"] is None
    assert git(org.root, "log", "-1", "--format=%ae %ce").split() == ["workforce@localhost"] * 2
    assert history.save(org, "nothing new") is None
    assert not git(org.root, "remote")


def test_what_is_left_out(tmp_path):
    org = make_org(tmp_path, max_file_mb=1)
    root = org.root
    secrets = [".env", "a/.env.local", "secrets.yaml", "key.pem", "id_rsa", "credentials", "config.yaml",
               "api_token.json", "tokens/a.json", "Deploy.KEY"]
    for rel in [*secrets, "node_modules/x.js", ".venv/x", "__pycache__/x.pyc", ".godot/x", "big.bin", "ignored.log"]:
        write(root, rel)
    write(root, "big.bin", "x" * (1024 ** 2 + 1))
    write(root, "art/icon.png.import")
    write(root, ".gitignore", "*.log\n!.env\n")
    history.save(org)
    history.save(org)
    assert saved(org) == [".gitignore", "art/icon.png.import"]
    assert (root / ".gitignore").read_bytes() == b"*.log\n!.env\n"
    assert [f.text for f in org.feed if "big.bin" in f.text] == [
        "big.bin is over the history size limit, so it isn't kept in the history."]


def test_exclude_patterns_cover_the_secret_files():
    names = [".env", ".env.prod", "secret.env", "secrets.json", "secret.toml", "a.pem", "a.key", "a.p12", "a.pfx",
             "a.keystore", "a.jks", "id_rsa", "id_ed25519.pub", "id_ecdsa", "id_dsa", "credential", "credentials.db",
             ".npmrc", ".pypirc", ".netrc", ".git-credentials", "config.yaml", "my-token-1.json"]
    for name in names:
        assert SECRET_FILE.search(name), name
        assert any(fnmatch.fnmatchcase(name, p) for p in history.SECRET_PATTERNS), name
    for pattern in history.SECRET_PATTERNS:
        assert SECRET_FILE.search(pattern.replace("*", "a")), pattern


def test_a_repository_inside_the_folder(tmp_path):
    org = make_org(tmp_path)
    root = org.root
    write(root, "app/main.py", "one")
    write(root, "app/.env")
    write(root, "app/.gitignore", "out/\n")
    write(root, "app/out/built.txt")
    git(root / "app", "init", "-q")
    history.save(org)
    assert saved(org) == ["app/.gitignore", "app/main.py"]
    assert "160000" not in git(root, "ls-files", "-s")
    write(root, "app/main.py", "two")
    write(root, "app/more.py")
    history.save(org)
    assert saved(org) == ["app/.gitignore", "app/main.py", "app/more.py"]


def snapshot(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_their_own_git_is_never_written(tmp_path):
    org = make_org(tmp_path)
    git(org.root, "init", "-q")
    write(org.root, "a.txt")
    before = snapshot(org.root / ".git")
    assert history.save(org) is None
    assert history.status(org) == history.NOT_OURS and not org.history_on and not alerts(org)
    with pytest.raises(history.HistoryError):
        history.log(org)
    assert snapshot(org.root / ".git") == before


def test_a_repository_above_is_never_touched(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    before = snapshot(tmp_path / ".git")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / ".git"))
    org = make_org(tmp_path, root=tmp_path / "business")
    write(org.root, "a.txt")
    assert history.save(org)
    (org.root / ".git" / "HEAD").unlink()           # broken: it fails rather than looking further up
    write(org.root, "b.txt")
    assert history.save(org) is None
    monkeypatch.delenv("GIT_DIR")
    assert snapshot(tmp_path / ".git") == before


def test_settings_put_back_and_old_locks_cleared(tmp_path):
    org = make_org(tmp_path)
    history.save(org)
    dot = org.root / ".git"
    with open(dot / "config", "a") as f:
        f.write('[filter "x"]\n\tclean = false\n')
    write(org.root, ".gitattributes", "* filter=x\n")
    lock = write(dot, "index.lock", "")
    assert history.save(org) is None and lock.exists() and not alerts(org)      # someone's at work: next time
    os.utime(lock, (1, 1))
    assert history.save(org)
    assert "filter" not in (dot / "config").read_text()


def test_looking_back_and_putting_back(tmp_path):
    org = make_org(tmp_path)
    root = org.root
    write(root, "docs/a.txt", "old\r\n")
    write(root, "gone.txt", "here")
    history.save(org)
    first = history.log(org)[0]["id"]
    write(root, "docs/a.txt", "new\n")
    (root / "gone.txt").unlink()
    history.save(org, "Change", "Sam")
    write(root, "docs/a.txt", "unsaved")

    assert [v["title"] for v in history.log(org, "gone.txt")] == ["Change", "First saved version"]
    assert history.show(org, "docs/a.txt", first) == b"old\r\n"
    history.restore(org, "gone.txt", first)
    history.restore(org, "docs/a.txt", first)
    assert (root / "gone.txt").read_text() == "here"
    assert (root / "docs/a.txt").read_bytes() == b"old\r\n"
    titles = [v["title"] for v in history.log(org, "docs/a.txt")]
    assert titles[0].startswith("Put back docs/a.txt from ") and titles[1] == "Before putting back gone.txt"
    assert history.show(org, "docs/a.txt", history.log(org)[1]["id"]) == b"unsaved"

    for path, version in [("docs/a.txt", "--output=x"), ("docs/a.txt", "HEAD"), ("docs/a.txt", "f" * 40),
                          ("../a", first), (".git/config", first), (".workforce/state.json", first),
                          ("docs", first), ("nope", first)]:
        with pytest.raises(history.HistoryError):
            history.restore(org, path, version)
    assert history.log(org, "--all") == []


def test_put_back_keeps_what_it_cant_save(tmp_path):
    org = make_org(tmp_path, max_file_mb=1)
    write(org.root, "a.bin", "small")
    history.save(org)
    big = write(org.root, "a.bin", "x" * (1024 ** 2 + 1))
    with pytest.raises(history.HistoryError, match="couldn't be saved first"):
        history.restore(org, "a.bin", history.log(org)[0]["id"])
    assert big.stat().st_size > 1024 ** 2


def test_no_git_and_switched_off(tmp_path, monkeypatch):
    org = make_org(tmp_path, enabled=False)
    write(org.root, "a.txt")
    assert history.save(org) is None and history.status(org) == history.OFF_SETTING
    org.cfg["history"]["enabled"] = True
    monkeypatch.setattr(history.shutil, "which", lambda name: None)
    assert history.save(org) is None and history.status(org) == history.NO_GIT
    assert not (org.root / ".git").exists() and not alerts(org)


def test_a_failing_git_never_fails_the_task(tmp_path, monkeypatch):
    org = make_org(tmp_path)

    def broken(*a, **k):
        raise history.HistoryError("disk trouble")

    async def go():
        await org.start(load=False, halted=True)
        boss = org.top_leaders()[0]
        monkeypatch.setattr(history, "_commit", broken)
        for _ in range(2):
            t = org.assign(by="human", assignee_id=boss.id, title="Work", instructions="Do it.")
            org.complete(t.id, by=boss.id, result="ok", ok=True)
            assert t.status == "done"
        await org.stop()

    run(go())
    assert len(alerts(org)) == 1 and "disk trouble" in alerts(org)[0]


def test_api(tmp_path):
    from workforce.server import create_app
    cfg = make_cfg(tmp_path)
    cfg["history"]["enabled"] = True
    with TestClient(create_app(cfg)) as c:
        root = tmp_path / "ws"
        write(root, "a.txt", "one")
        first = c.get("/api/history").json()
        assert first["on"] and first["reason"] == "" and first["versions"]
        c.post("/api/files/write", json={"path": "b.txt", "text": "one", "create": True})
        history.save(c.app.state.companies.get(None))
        v = c.get("/api/history", params={"path": "b.txt"}).json()["versions"][0]["id"]
        write(root, "b.txt", "two")
        assert c.get("/api/history/file", params={"path": "b.txt", "id": v}).text == "one"
        assert c.post("/api/history/restore", json={"path": "b.txt", "id": v}).json()["path"] == "b.txt"
        assert (root / "b.txt").read_text() == "one"
        assert c.post("/api/history/restore", json={"path": "b.txt", "id": "zz"}).status_code == 400
        assert c.get("/api/audit", params={"action": "put_back_file"}).json()["entries"]


def test_put_back_refuses_a_file_that_changed_since(tmp_path):
    org = make_org(tmp_path)
    f = write(org.root, "plan.md", "one")
    first = history.save(org)
    write(org.root, "plan.md", "two")
    seen = history.now(org, "plan.md")
    write(org.root, "plan.md", "three")
    with pytest.raises(history.HistoryError, match="changed since you looked"):
        history.restore(org, "plan.md", first, seen)
    assert f.read_text() == "three"
    history.restore(org, "plan.md", first, history.now(org, "plan.md"))
    assert f.read_text() == "one"
    f.unlink()
    assert history.now(org, "plan.md") == ""
    history.restore(org, "plan.md", first, "")
    assert f.read_text() == "one"


def test_private_folders_and_local_settings_stay_out(tmp_path):
    org = make_org(tmp_path)
    for rel in (".ssh/known", ".aws/config", ".claude/settings.local.json", "ok.txt"):
        write(org.root, rel)
    write(org.root, ".gitignore", "!.ssh/\n!settings.local.json\n")
    history.save(org)
    assert sorted(saved(org)) == [".gitignore", "ok.txt"]


def test_a_business_with_history_can_be_deleted(tmp_path):
    from workforce.companies import _unlock
    org = make_org(tmp_path)
    write(org.root, "a.txt")
    history.save(org)
    shutil.rmtree(org.root, **{"onexc" if sys.version_info >= (3, 12) else "onerror": _unlock})
    assert not org.root.exists()


def test_a_private_file_staff_staged_stays_out(tmp_path):
    org = make_org(tmp_path)
    write(org.root, "sample.txt")
    history.save(org)
    write(org.root, ".env", "KEY=dummy")
    write(org.root, "deep/api.key", "dummy")
    git(org.root, "add", "-f", ".env", "deep/api.key")
    write(org.root, "sample.txt", "two")
    v = history.save(org)
    assert saved(org) == ["sample.txt"] and (org.root / ".env").read_text() == "KEY=dummy"
    # Committed by hand it's in that one version, but Workforce never shows it, and the next save drops it.
    git(org.root, "add", "-f", ".env")
    git(org.root, "commit", "-qm", "by hand")
    by_hand = git(org.root, "rev-parse", "HEAD").strip()
    for fn in (history.show, history.restore):
        with pytest.raises(history.HistoryError, match="private"):
            fn(org, ".env", by_hand)
    assert history.save(org) not in (None, v) and saved(org) == ["sample.txt"]


def test_an_edit_during_the_save_before_a_put_back_is_kept(tmp_path, monkeypatch):
    org = make_org(tmp_path)
    f = write(org.root, "plan.md", "one")
    first = history.save(org)
    write(org.root, "plan.md", "two")
    seen, real = history.now(org, "plan.md"), history._commit

    def busy(*a):
        write(org.root, "plan.md", "staff just wrote this")
        return real(*a)
    monkeypatch.setattr(history, "_commit", busy)
    with pytest.raises(history.HistoryError, match="changed since you looked"):
        history.restore(org, "plan.md", first, seen)
    assert f.read_text() == "staff just wrote this"


def test_an_edit_while_the_old_version_is_written_is_kept(tmp_path, monkeypatch):
    org = make_org(tmp_path)
    f = write(org.root, "plan.md", "one")
    first = history.save(org)
    write(org.root, "plan.md", "two")
    seen, real = history.now(org, "plan.md"), type(f).write_bytes

    def busy(self, data):
        if self.name.startswith(".edit-"):
            real(f, b"three")
        return real(self, data)
    monkeypatch.setattr(type(f), "write_bytes", busy)
    with pytest.raises(history.HistoryError, match="changed since you looked"):
        history.restore(org, "plan.md", first, seen)
    assert f.read_text() == "three" and not list(org.root.glob(".edit-*"))
