"""File management in the workspace: upload, download, zip, folders, rename, move, edit, delete and restore."""
import io
import os
import zipfile

from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce.server import create_app


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    cfg = make_cfg(tmp_path)
    return TestClient(create_app(cfg))


def test_upload_download_and_list(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        root = c.app.state.org.root
        r = c.post("/api/files/upload?dir=.&name=brief.txt", content=b"hello brief")
        assert r.status_code == 200 and r.json()["path"] == "brief.txt"
        again = c.post("/api/files/upload?dir=.&name=brief.txt", content=b"second").json()
        assert again["path"] == "brief (1).txt", "uploads never overwrite"
        assert (root / "brief.txt").read_bytes() == b"hello brief"
        d = c.get("/api/file/download?path=brief.txt")
        assert d.content == b"hello brief" and "attachment" in d.headers["content-disposition"]
        names = {i["name"] for i in c.get("/api/files?path=.").json()}
        assert {"brief.txt", "brief (1).txt"} <= names
        assert c.post("/api/files/upload?dir=.&name=../escape.txt", content=b"x").status_code == 400
        assert c.post("/api/files/upload?dir=../..&name=x.txt", content=b"x").status_code == 400
        assert c.post("/api/files/upload?dir=.workforce&name=x.txt", content=b"x").status_code == 400


def test_folders_rename_move_and_zip(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        root = c.app.state.org.root
        assert c.post("/api/files/mkdir", json={"dir": ".", "name": "research"}).json()["ok"]
        assert c.post("/api/files/mkdir", json={"dir": ".", "name": "research"}).status_code == 409
        c.post("/api/files/upload?dir=.&name=notes.md", content=b"# Notes")
        r = c.post("/api/files/rename", json={"path": "notes.md", "new_name": "market.md"}).json()
        assert r["path"] == "market.md"
        r = c.post("/api/files/move", json={"path": "market.md", "dest_dir": "research"}).json()
        assert r["path"] == "research/market.md" and (root / "research" / "market.md").exists()
        assert c.post("/api/files/move", json={"path": "research", "dest_dir": "research"}).status_code == 400
        z = c.get("/api/files/zip?path=research")
        assert z.status_code == 200
        with zipfile.ZipFile(io.BytesIO(z.content)) as zf:
            assert zf.read("market.md") == b"# Notes"


def test_edit_and_create_text_files(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        root = c.app.state.org.root
        assert c.post("/api/files/write", json={"path": "plan.md", "text": "draft", "create": True}).json()["ok"]
        assert c.post("/api/files/write", json={"path": "plan.md", "text": "x", "create": True}).status_code == 409
        assert c.post("/api/files/write", json={"path": "plan.md", "text": "final — v2"}).json()["ok"]
        assert (root / "plan.md").read_text(encoding="utf-8") == "final — v2"
        assert c.post("/api/files/write", json={"path": "missing.md", "text": "x"}).status_code == 404
        seen = next(i["mtime"] for i in c.get("/api/files").json() if i["path"] == "plan.md")
        r = c.post("/api/files/write", json={"path": "plan.md", "text": "mine", "expected_mtime": seen}).json()
        os.utime(root / "plan.md", (r["mtime"] + 5, r["mtime"] + 5))          # someone on the team saved it meanwhile
        late = c.post("/api/files/write", json={"path": "plan.md", "text": "mine, later", "expected_mtime": r["mtime"]})
        assert late.status_code == 409 and "changed while you were editing" in late.json()["detail"]
        assert (root / "plan.md").read_text(encoding="utf-8") == "mine"


def test_delete_goes_to_recently_deleted_and_restores(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        root = c.app.state.org.root
        c.post("/api/files/mkdir", json={"dir": ".", "name": "site"})
        c.post("/api/files/upload?dir=site&name=index.html", content=b"<h1>hi</h1>")
        assert c.post("/api/files/delete", json={"path": "site"}).json()["ok"]
        assert not (root / "site").exists()
        assert "site" not in {i["name"] for i in c.get("/api/files").json()}
        items = c.get("/api/files/trash").json()["items"]
        assert items[0]["path"] == "site" and items[0]["dir"]
        assert c.post("/api/files/restore", json={"id": items[0]["id"]}).json()["path"] == "site"
        assert (root / "site" / "index.html").read_bytes() == b"<h1>hi</h1>"
        assert c.get("/api/files/trash").json()["items"] == []
        c.post("/api/files/delete", json={"path": "site/index.html"})
        assert c.post("/api/files/empty_trash").json()["removed"] == 1
        assert c.post("/api/files/delete", json={"path": "."}).status_code == 400


def test_file_changes_refused_from_other_websites(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        evil = {"Origin": "https://evil.example"}
        assert c.post("/api/files/upload?dir=.&name=a.txt", content=b"x", headers=evil).status_code == 403
        assert c.post("/api/files/delete", json={"path": "a.txt"}, headers=evil).status_code == 403


def test_copy_path_gives_the_full_path_and_stays_inside_the_workspace(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        root = c.app.state.org.root
        (root / "art").mkdir(exist_ok=True)
        (root / "art" / "cover.png").write_bytes(b"x")
        r = c.get("/api/files/abspath?path=art/cover.png")
        assert r.status_code == 200 and r.json()["path"] == str((root / "art" / "cover.png").resolve())
        assert c.get("/api/files/abspath?path=.").json()["path"] == str(root.resolve())
        assert c.get("/api/files/abspath?path=../outside.txt").status_code == 400
        assert c.get("/api/files/abspath?path=nope.txt").status_code == 404
