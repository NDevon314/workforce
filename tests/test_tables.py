"""Records tables: column types and validation, the caps, atomic saves, query filters and sorting, private columns
(tools, feed, audit, search), CSV export quoting, the CSV import preview and confirm, the API, tool permissions and
restart persistence."""
import csv
import io
import json

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import prompts, search, tables
from workforce.org import Org, OrgError
from workforce.tools import ToolError, tools_for

ORDERS = ("customer, footage_min:number, tier:choice(basic|pro|studio), price:number, status:choice(open|done), "
          "due:date, paid:bool, file:link, email:text:private")
SECRET_EMAIL = "ann.private@example.com"


async def _org(tmp_path, cfg=None):
    org = Org(cfg or make_cfg(tmp_path))
    await org.start(load=cfg is not None)
    ceo, cos = org.top_leaders()[0], org.comms_agent()
    for a in (ceo, cos):
        org.runtimes[a.id].pause()        # nobody takes turns during the test
    return org, ceo, cos


async def _call(org, agent, tool, args):
    rt = org.runtimes[agent.id]
    return await rt.tools[tool].handler(rt, args)


def _audit(org):
    path = org.meta / "audit.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _orders(org):
    t = tables.create(org, "orders", ORDERS)
    rows = [
        {"customer": "Ann", "footage_min": 30, "tier": "pro", "price": 120, "status": "open", "due": "2026-12-20",
         "paid": "yes", "email": SECRET_EMAIL},
        {"customer": "Bob", "footage_min": 5, "tier": "basic", "price": "45.50", "status": "done", "due": "2026-11-01",
         "paid": False},
        {"customer": "Cy Smith", "footage_min": 90, "tier": "Studio", "price": "$1,200", "status": "open"},
    ]
    return t, [tables.add_row(org, "orders", r) for r in rows]


# ------------------------------------------------------------------ types and validation
def test_columns_types_and_validation(tmp_path):
    async def go():
        org, _, _ = await _org(tmp_path)
        cols = tables.parse_columns(ORDERS)
        by = {c["name"]: c for c in cols}
        assert [c["type"] for c in cols] == ["text", "number", "choice", "number", "choice", "date", "bool", "link", "text"]
        assert by["tier"]["options"] == ["basic", "pro", "studio"] and by["email"]["private"]
        assert tables.parse_columns([{"name": "Amount", "type": "money"}])[0]["type"] == "number", "aliases"
        assert tables.parse_columns("a:choice(x, y), b")[1]["name"] == "b", "commas inside ( ) stay in the options"
        for bad, msg in [("a:colour", "Unknown column type"), ("a, A", "Two columns"), ("id", "used by every row"),
                         ("a=b", "can't contain"), ("st:choice", "needs its options"), ("", "Give the columns"),
                         ("x" * 41, "at most 40")]:
            with pytest.raises(OrgError, match=msg):
                tables.parse_columns(bad)

        t, rows = _orders(org)
        ann, bob, cy = rows
        assert ann["values"]["paid"] is True and bob["values"]["paid"] is False
        assert bob["values"]["price"] == 45.5 and cy["values"]["price"] == 1200, "$ and , are read"
        assert cy["values"]["tier"] == "studio", "a choice is stored as its option"
        assert "due" not in cy["values"], "empty cells aren't stored"
        cases = [({"price": "cheap"}, "isn't a number"), ({"due": "Dec 20"}, "isn't a date"),
                 ({"paid": "maybe"}, "use yes or no"), ({"tier": "gold"}, "must be one of"),
                 ({"file": "../outside.txt"}, "outside the company workspace"),
                 ({"file": ".workforce/state.json"}, "reserved"), ({"nope": 1}, "has no column"),
                 ({"price": [1, 2]}, "one value"), ({"price": float("nan")}, "isn't a number")]
        for fields, msg in cases:
            with pytest.raises(OrgError, match=msg):
                tables.add_row(org, "orders", fields)
        r = tables.add_row(org, "orders", {"customer": "Dee", "file": "orders\\dee.mp4", "due": "2027-01-05T10:00"})
        assert r["values"]["file"] == "orders/dee.mp4" and r["values"]["due"] == "2027-01-05"
        assert tables.parse_fields("customer=Eve; price=10") == {"customer": "Eve", "price": "10"}
        assert tables.parse_fields('{"customer": "Eve"}') == {"customer": "Eve"}
        with pytest.raises(OrgError, match="JSON object"):
            tables.parse_fields("{nope")
        tables.update_row(org, "orders", ann["id"], {"price": "", "status": "done"})
        assert "price" not in ann["values"] and ann["values"]["status"] == "done", "an empty value clears a cell"
        with pytest.raises(OrgError, match="No row"):
            tables.update_row(org, "orders", "rw_nope", {"price": 1})
        with pytest.raises(OrgError, match="No table"):
            tables.get(org, "nope")
        assert tables.get(org, "ORDERS") is t and tables.get(org, t["id"]) is t
        with pytest.raises(OrgError, match="already a table"):
            tables.create(org, "Orders", "a")

        # Columns: type changes convert existing values, or change nothing when one can't be converted.
        tables.edit_column(org, "orders", "footage_min", name="minutes")
        assert ann["values"]["minutes"] == 30 and "footage_min" not in ann["values"]
        with pytest.raises(OrgError, match="can't be converted"):
            tables.edit_column(org, "orders", "customer", type="number")
        assert tables.get_column(t, "customer")["type"] == "text"
        tables.edit_column(org, "orders", "minutes", type="text")
        assert ann["values"]["minutes"] == "30"
        tables.add_column(org, "orders", "notes")
        tables.delete_column(org, "orders", "notes")
        with pytest.raises(OrgError, match="has no column"):
            tables.get_column(t, "notes")
        await org.stop()
    run(go())


# ------------------------------------------------------------------ caps
def test_caps(tmp_path, monkeypatch):
    async def go():
        org, _, _ = await _org(tmp_path)
        tables.create(org, "notes", "text")
        with pytest.raises(OrgError, match="at most 2,000"):
            tables.add_row(org, "notes", {"text": "x" * 2001})
        tables.add_row(org, "notes", {"text": "x" * 2000})
        monkeypatch.setattr(tables, "MAX_ROWS", 3)
        tables.add_row(org, "notes", {"text": "b"})
        tables.add_row(org, "notes", {"text": "c"})
        with pytest.raises(OrgError, match="is full"):
            tables.add_row(org, "notes", {"text": "d"})
        monkeypatch.setattr(tables, "MAX_TABLES", 2)
        tables.create(org, "leads", "name")
        with pytest.raises(OrgError, match="already has 2 tables"):
            tables.create(org, "third", "name")
        with pytest.raises(OrgError, match="at most 30 columns"):
            tables.parse_columns(", ".join(f"c{i}" for i in range(31)))
        await org.stop()
    run(go())


# ------------------------------------------------------------------ atomic save and reload
def test_atomic_save_and_reload(tmp_path, monkeypatch):
    async def go():
        org, _, _ = await _org(tmp_path)
        t, rows = _orders(org)
        path = org.meta / "tables" / "orders.json"
        assert path.exists() and not list((org.meta / "tables").glob("*.tmp"))
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["name"] == "orders" and len(saved["rows"]) == 3
        org.save_state()
        assert SECRET_EMAIL not in (org.meta / "state.json").read_text(encoding="utf-8"), "rows stay out of state.json"

        # A write that fails halfway leaves the old file whole.
        def boom(*a, **k):
            raise PermissionError("busy")
        with monkeypatch.context() as m:     # (not monkeypatch.undo(): that would also undo the private HOME)
            m.setattr(tables.os, "replace", boom)
            m.setattr(tables.time, "sleep", lambda s: None)
            with pytest.raises(OrgError, match="busy"):
                tables.add_row(org, "orders", {"customer": "Zed"})
        assert len(json.loads(path.read_text(encoding="utf-8"))["rows"]) == 3
        assert len(t["rows"]) == 3, "the row that couldn't be saved isn't kept"

        st = tables.Store(org.meta, tables.private_dir(org))      # what a fresh start reads
        again = st.tables["orders"]
        assert [r["id"] for r in again["rows"]] == [r["id"] for r in rows]
        assert again["columns"] == t["columns"] and again["rows"][0]["values"]["email"] == SECRET_EMAIL
        (org.meta / "tables" / "broken.json").write_text("{not json", encoding="utf-8")
        assert set(tables.Store(org.meta, tables.private_dir(org)).tables) == {"orders"}, "a broken file is skipped"
        tables.delete(org, "orders")
        assert not path.exists() and list((org.meta / "tables" / "deleted").glob("orders-*.json"))
        assert tables.count(org) == 0
        await org.stop()
    run(go())


# ------------------------------------------------------------------ query filters and sort
def test_query_filters_and_sort(tmp_path):
    async def go():
        org, _, _ = await _org(tmp_path)
        t, (ann, bob, cy) = _orders(org)

        def ids(where=None, sort=None, limit=None):
            return [r["values"]["customer"] for r in tables.query(org, "orders", where, sort, limit)[1]]
        assert ids("status=open") == ["Ann", "Cy Smith"]
        assert ids("status=OPEN") == ["Ann", "Cy Smith"], "text compares ignore case"
        assert ids("status!=open") == ["Bob"]
        assert ids("price>100") == ["Ann", "Cy Smith"]
        assert ids("price>=120") == ["Ann", "Cy Smith"]
        assert ids("price<120") == ["Bob"]
        assert ids("price<=45.5") == ["Bob"]
        assert ids("due<2026-12-31") == ["Ann", "Bob"], "an empty date never matches <"
        assert ids("due>2026-12-01") == ["Ann"]
        assert ids("due=") == ["Cy Smith"], "col= finds empty cells"
        assert ids("due!=") == ["Ann", "Bob"]
        assert ids("customer~smith") == ["Cy Smith"]
        assert ids("paid=yes") == ["Ann"] and ids("paid=no") == ["Bob"]
        assert ids("status=open, price>500") == ["Cy Smith"] and ids("status=open and price>500") == ["Cy Smith"]
        assert ids(["tier=pro"]) == ["Ann"]
        assert ids(f"id={bob['id']}") == ["Bob"]
        for bad, msg in [("price>lots", "isn't a number"), ("due<soon", "isn't a date"), ("colour=red", "has no column"),
                         ("status", "Can't read the filter"), ("paid>yes", "filter it with = or !=")]:
            with pytest.raises(OrgError, match=msg):
                tables.query(org, "orders", bad)
        assert ids(sort="price") == ["Bob", "Ann", "Cy Smith"]
        assert ids(sort="-price") == ["Cy Smith", "Ann", "Bob"]
        assert ids(sort="price desc") == ["Cy Smith", "Ann", "Bob"]
        assert ids(sort="due") == ["Bob", "Ann", "Cy Smith"] and ids(sort="-due") == ["Ann", "Bob", "Cy Smith"], \
            "empty cells sort last either way"
        assert ids(sort="status, -price") == ["Bob", "Cy Smith", "Ann"], "done before open; then the higher price"
        assert ids(sort="customer", limit=2) == ["Ann", "Bob"]
        _, rows, matched = tables.query(org, "orders", "status=open", limit=1)
        assert matched == 2 and len(rows) == 1

        text = tables.render(*tables.query(org, "orders", "status=open", "-price", 1), reveal=True)
        assert text.splitlines()[0] == "orders: 2 of 3 rows match, showing 1."
        assert text.splitlines()[1].startswith("id | customer | footage_min | tier | price")
        assert cy["id"] in text and "Ann" not in text
        await org.stop()
    run(go())


def test_tool_output_is_capped_for_small_models(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        tables.create(org, "pages", "title, body")
        for i in range(60):
            tables.add_row(org, "pages", {"title": f"Page {i}", "body": "word | " * 200})
        out = await _call(org, ceo, "table_query", {"table": "pages", "limit": 500})
        assert len(out) <= tables.OUT_CHARS + 200
        assert "50 of 60" not in out and "60 of 60 rows match, showing 50." in out, "limit is capped at 50"
        assert "rows cut to fit" in out
        assert "word / word" in out and "…" in out, "cells are cut and | can't break the table"
        await org.stop()
    run(go())


# ------------------------------------------------------------------ privacy
def test_private_columns_masked_for_workers_and_kept_out_of_feed_audit_and_search(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        w = org.hire(kind="worker", tier="junior", title="Editor", specialty="", parent_id=ceo.id, by="human")
        out = await _call(org, ceo, "table_create", {"name": "orders", "columns": "email:text:private, " + ORDERS.replace(", email:text:private", "")})
        assert "email (text, private)" in out
        ann = tables.add_row(org, "orders", {"customer": "Ann", "email": SECRET_EMAIL, "status": "open"})
        # Workers see (private); leaders see the value.
        wout = await _call(org, w, "table_query", {"table": "orders"})
        assert SECRET_EMAIL not in wout and tables.MASK in wout and "Private (hidden from workers): email" in wout
        assert SECRET_EMAIL in await _call(org, ceo, "table_query", {"table": "orders"})
        assert SECRET_EMAIL in await _call(org, cos, "table_query", {"table": "orders"})
        with pytest.raises(ToolError, match="private"):
            await _call(org, w, "table_query", {"table": "orders", "where": "email~example"})
        with pytest.raises(ToolError, match="private"):
            await _call(org, w, "table_query", {"table": "orders", "sort": "email"})
        out = await _call(org, w, "table_add_row", {"table": "orders", "fields": {"customer": "Bo", "email": "bo@x.org"}})
        assert "bo@x.org" not in out and "email=(private)" in out
        out = await _call(org, w, "table_update_row", {"table": "orders", "row_id": ann["id"],
                                                       "fields": '{"email": "ann2.secret@example.com", "status": "done"}'})
        assert "ann2.secret" not in out and "status=done" in out
        tables.update_row(org, "orders", ann["id"], {"email": SECRET_EMAIL})
        # The row's label never comes from a private column (email is the first column here).
        assert tables.row_label(tables.get(org, "orders"), ann) == "Ann"

        for secret in (SECRET_EMAIL, "ann2.secret", "bo@x.org"):
            assert not any(secret in f.text for f in org.feed), "never in the feed"
            assert secret not in (org.meta / "audit.jsonl").read_text(encoding="utf-8"), "never in the audit log"
            assert secret not in (org.meta / "events-recent.jsonl").read_text(encoding="utf-8"), "never in dashboard events"
        assert any("made a table: orders" in f.text for f in org.feed)
        edits = [e for e in _audit(org) if e["action"] == "table_row_edit"]
        assert edits and edits[0]["detail"]["after"]["email"] == tables.MASK and edits[0]["entity"]["name"] == "orders"
        assert search.search(org, "example.com", kinds=["row"]) == []
        assert search.search(org, SECRET_EMAIL.split("@")[0], kinds=["row"]) == []
        hits = search.search(org, "Ann", kinds=["row"])
        assert hits and hits[0]["id"] == ann["id"] and hits[0]["table"] == "orders" and hits[0]["link"] == f"row:{ann['id']}"
        assert SECRET_EMAIL not in json.dumps(hits)
        await org.stop()
    run(go())


# ------------------------------------------------------------------ CSV
def test_csv_export_quotes_formulas(tmp_path):
    async def go():
        org, _, _ = await _org(tmp_path)
        tables.create(org, "leads", "name, note, score:number, @handle")
        tables.add_row(org, "leads", {"name": "=HYPERLINK(\"http://x\")", "note": "+1 call", "score": -5})
        tables.add_row(org, "leads", {"name": "@SUM(A1)", "note": "-2 days", "@handle": "fine"})
        tables.add_row(org, "leads", {"name": "Plain", "note": "ok"})
        text = tables.export_csv(org, "leads")
        rows = list(csv.reader(io.StringIO(text)))
        assert rows[0][:5] == ["id", "name", "note", "score", "'@handle"]
        assert rows[1][1] == "'=HYPERLINK(\"http://x\")" and rows[1][2] == "'+1 call" and rows[1][3] == "-5"
        assert rows[2][1] == "'@SUM(A1)" and rows[2][2] == "'-2 days"
        assert rows[3][1] == "Plain"
        assert any(e["action"] == "table_export" for e in _audit(org))
        await org.stop()
    run(go())


def test_csv_import_preview_then_confirm(tmp_path, monkeypatch):
    async def go():
        org, _, _ = await _org(tmp_path)
        tables.create(org, "orders", "customer, price:number, status:choice(open|done), email:text:private")
        csv_text = ("\ufeffCustomer,Price,Status,Email,Ignored\n"
                    "Ann,120,open,a@x.org,zz\n"
                    "Bob,lots,open,,\n"             # a bad number: reported, skipped
                    "'=Cy,\"1,200\",done,,\n"       # an exported, quoted formula comes back as text
                    ",,,,\n")
        p = tables.import_preview(org, "orders", csv_text)
        assert p["can_import"] and p["count"] == 2 and p["error_count"] == 1 and not p["new"]
        assert p["errors"][0]["line"] == 3 and "isn't a number" in p["errors"][0]["error"]
        assert p["skipped_columns"] == ["Ignored"]
        assert p["sample"][1] == {"customer": "=Cy", "price": 1200, "status": "done"}
        assert len(tables.get(org, "orders")["rows"]) == 0, "a preview changes nothing"
        r = tables.import_confirm(org, p["token"])
        assert r["added"] == 2 and len(tables.get(org, "orders")["rows"]) == 2
        with pytest.raises(OrgError, match="expired or was already used"):
            tables.import_confirm(org, p["token"])
        imp = [e for e in _audit(org) if e["action"] == "table_import"]
        assert imp and imp[0]["detail"]["rows"] == 2 and "a@x.org" not in json.dumps(imp)

        # Into a new table: columns and their types come from the CSV.
        p = tables.import_preview(org, "Page manifest", "page,title,done,due,zip\n1,Cat,yes,2027-01-01,007\n2,Dog,no,,010\n")
        assert p["new"] and [(c["name"], c["type"]) for c in p["columns"]] == \
            [("page", "number"), ("title", "text"), ("done", "bool"), ("due", "date"), ("zip", "text")]
        assert tables.find(org, "Page manifest") is None
        tables.import_confirm(org, p["token"])
        t = tables.get(org, "Page manifest")
        assert t["slug"] == "page-manifest" and t["rows"][1]["values"] == {"page": 2, "title": "Dog", "done": False, "zip": "010"}

        # Too many rows: the preview says so and can't be confirmed.
        monkeypatch.setattr(tables, "MAX_ROWS", 3)
        p = tables.import_preview(org, "orders", "customer\nA\nB\n")
        assert not p["can_import"] and "Only 1 more rows fit" in p["problem"] and p["token"] == ""
        with pytest.raises(OrgError, match="None of the CSV's columns"):
            tables.import_preview(org, "orders", "colour\nred\n")
        with pytest.raises(OrgError, match="empty"):
            tables.import_preview(org, "orders", "")
        # An old preview expires.
        monkeypatch.setattr(tables, "MAX_ROWS", 5000)
        p = tables.import_preview(org, "orders", "customer\nZed\n")
        tables.store(org).pending[p["token"]]["ts"] -= tables.IMPORT_TTL_S + 1
        with pytest.raises(OrgError, match="expired"):
            tables.import_confirm(org, p["token"])
        await org.stop()
    run(go())


# ------------------------------------------------------------------ API
def test_api_routes(tmp_path):
    from workforce.server import create_app
    evil = {"Origin": "https://evil.example"}
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        org = c.app.state.org
        assert c.get("/api/tables").json()["tables"] == []
        assert c.post("/api/tables", json={"name": "orders", "columns": "a"}, headers=evil).status_code == 403
        r = c.post("/api/tables", json={"name": "Orders", "columns": [
            {"name": "customer"}, {"name": "price", "type": "number"},
            {"name": "status", "type": "choice", "options": ["open", "done"]}, {"name": "email", "private": True}]})
        assert r.status_code == 200, r.text
        assert r.json()["slug"] == "orders" and r.json()["rows"] == 0
        assert c.post("/api/tables", json={"name": "x", "columns": "a:colour"}).status_code == 400
        row = c.post("/api/tables/orders/rows", json={"fields": {"customer": "Ann", "price": "120", "email": SECRET_EMAIL}})
        assert row.status_code == 200 and row.json()["values"]["price"] == 120
        rid = row.json()["id"]
        assert c.post("/api/tables/orders/rows", json={"fields": {"price": "x"}}).status_code == 400
        assert c.post("/api/tables/nope/rows", json={"fields": {"a": 1}}).status_code == 404
        assert c.patch(f"/api/tables/orders/rows/{rid}", json={"fields": {"status": "done"}}).json()["values"]["status"] == "done"
        assert c.patch("/api/tables/orders/rows/rw_nope", json={"fields": {"status": "done"}}).status_code == 404
        assert c.patch(f"/api/tables/orders/rows/{rid}", json={"fields": {"status": "x"}}, headers=evil).status_code == 403
        got = c.get("/api/tables/orders").json()
        assert got["row_list"][0]["values"]["email"] == SECRET_EMAIL, "the boss sees private columns"
        listed = c.get("/api/tables").json()
        assert listed["tables"][0]["rows"] == 1 and listed["in_prompts"].startswith("Tables")
        assert listed["caps"] == {"tables": 50, "rows": 5000, "cell": 2000, "columns": 30}
        # columns
        assert c.post("/api/tables/orders/columns", json={"name": "due", "type": "date"}).status_code == 200
        assert c.post("/api/tables/orders/columns", json={"name": "due"}).status_code == 400
        assert c.patch("/api/tables/orders/columns/due", json={"name": "due date"}).json()["name"] == "due date"
        assert c.patch("/api/tables/orders/columns/nope", json={"name": "x"}).status_code == 404
        assert c.patch("/api/tables/orders/columns/email", json={"private": False}).json()["private"] is False
        assert c.delete("/api/tables/orders/columns/due date").json() == {"ok": True}
        assert c.delete("/api/tables/orders/columns/email", headers=evil).status_code == 403
        # table
        assert c.patch("/api/tables/orders", json={"name": "Sales orders"}).json()["name"] == "Sales orders"
        assert c.get("/api/tables/sales orders").status_code == 200 and c.get("/api/tables/orders").status_code == 200
        # export and import
        ex = c.get("/api/tables/orders/export.csv")
        assert ex.status_code == 200 and ex.headers["content-type"].startswith("text/csv") and "Ann" in ex.text
        assert c.post("/api/tables/import/preview", json={"table": "orders", "csv": "customer\nBo\n"}, headers=evil).status_code == 403
        pv = c.post("/api/tables/import/preview", json={"table": "orders", "csv": "customer,price\nBo,5\nCy,6\n"}).json()
        assert pv["count"] == 2 and pv["can_import"]
        assert c.post("/api/tables/import/confirm", json={"token": pv["token"]}, headers=evil).status_code == 403
        assert c.post("/api/tables/import/confirm", json={"token": pv["token"]}).json()["added"] == 2
        assert c.post("/api/tables/import/confirm", json={"token": pv["token"]}).status_code == 410
        assert c.get("/api/tables/orders").json()["rows"] == 3
        # delete
        assert c.delete(f"/api/tables/orders/rows/{rid}").json() == {"ok": True}
        assert c.delete(f"/api/tables/orders/rows/{rid}").status_code == 404
        assert c.delete("/api/tables/orders", headers=evil).status_code == 403
        assert c.delete("/api/tables/orders").json() == {"ok": True}
        assert c.get("/api/tables/orders").status_code == 404
        acts = {e["action"] for e in _audit(org)}
        assert {"table_create", "table_edit", "table_delete", "table_column_add", "table_column_edit",
                "table_column_delete", "table_row_add", "table_row_edit", "table_row_delete", "table_import",
                "table_export"} <= acts
        assert c.get("/api/search?q=Bo&kinds=row").status_code == 200


# ------------------------------------------------------------------ tool permissions
def test_tool_permissions(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        w = org.hire(kind="worker", tier="junior", title="Clerk", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[w.id].pause()
        wt, ct, st = org.runtimes[w.id].tools, org.runtimes[ceo.id].tools, org.runtimes[cos.id].tools
        assert {"table_list", "table_query", "table_add_row", "table_update_row"} <= set(wt)
        assert "table_create" not in wt, "a worker can't create tables"
        assert {"table_list", "table_query", "table_add_row", "table_update_row", "table_create"} <= set(ct)
        assert {"table_list", "table_query"} <= set(st) and "table_create" not in st
        assert "table_create" not in {t.name for t in tools_for("worker", org.cfg)}
        # Even called directly, a worker is refused.
        from workforce.tools.tables import table_create
        with pytest.raises(ToolError, match="Only leaders"):
            await table_create(org.runtimes[w.id], {"name": "x", "columns": "a"})
        # Until the business has a table, only table_create is offered (small prompts stay small).
        names = lambda rt: {s["name"] for s in rt.tool_specs()}   # noqa: E731
        assert not names(org.runtimes[w.id]) & {"table_list", "table_query", "table_add_row", "table_update_row"}
        assert "table_create" in names(org.runtimes[ceo.id]) and "table_query" not in names(org.runtimes[ceo.id])
        with pytest.raises(ToolError, match="Unknown column type"):
            await _call(org, ceo, "table_create", {"name": "x", "columns": "a:colour"})
        await _call(org, ceo, "table_create", {"name": "leads", "columns": "name, status:choice(new|won)"})
        assert {"table_query", "table_add_row"} <= names(org.runtimes[w.id])
        out = await _call(org, w, "table_add_row", {"table": "leads", "fields": "name=Acme; status=new"})
        rid = out.split()[2]
        assert rid.startswith("rw_")
        out = await _call(org, w, "table_update_row", {"table": "leads", "row_id": rid, "fields": {"status": "won"}})
        assert "status=won" in out
        with pytest.raises(ToolError, match="must be one of"):
            await _call(org, w, "table_update_row", {"table": "leads", "row_id": rid, "fields": {"status": "lost"}})
        with pytest.raises(ToolError, match="No table"):
            await _call(org, w, "table_query", {"table": "nope"})
        assert "leads (1 rows): name (text), status (choice: new|won)" in await _call(org, w, "table_list", {})
        r = tables.get(org, "leads")["rows"][0]
        assert r["created_by"] == w.id and r["updated_by"] == w.id
        await org.stop()
    run(go())


# ------------------------------------------------------------------ briefing and restart
def test_briefing_line_and_restart_persistence(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        org, ceo, cos = await _org(tmp_path)
        assert tables.prompt_line(org) == "" and "Tables (records" not in prompts.briefing(org, ceo, [])
        _orders(org)
        tables.create(org, "leads", "name")
        line = tables.prompt_line(org)
        assert line == "Tables (records; read with table_query): orders (3 rows), leads (0 rows)."
        assert line in prompts.briefing(org, ceo, []) and line in prompts.comms_briefing(org, cos, [])
        w = org.hire(kind="worker", tier="junior", title="Clerk", specialty="", parent_id=ceo.id, by="human")
        assert line not in prompts.worker_system(org, w), "workers don't get the line"
        await org.stop()

        org2, ceo2, _ = await _org(tmp_path, cfg=cfg)
        assert [t["name"] for t in tables.all_tables(org2)] == ["orders", "leads"]
        t = tables.get(org2, "orders")
        assert len(t["rows"]) == 3 and t["rows"][0]["values"]["email"] == SECRET_EMAIL
        assert tables.query(org2, "orders", "status=open")[2] == 2
        assert "orders (3 rows)" in await _call(org2, ceo2, "table_list", {})
        await org2.stop()
    run(go())


# ------------------------------------------------------------------ review fixes
def _files_text(root):
    out = []
    for p in root.rglob("*"):
        if p.is_file():
            try:
                out.append(p.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass
    return "\n".join(out)


def test_private_values_are_kept_outside_the_workspace(tmp_path):
    async def go():
        org, _, _ = await _org(tmp_path)
        t, (ann, _, _) = _orders(org)
        org.save_state()
        table_file = org.meta / "tables" / "orders.json"
        saved = json.loads(table_file.read_text(encoding="utf-8"))
        assert saved["rows"][0]["values"]["email"] == tables.MASK, "the table file keeps a placeholder"
        assert SECRET_EMAIL not in _files_text(org.root), "no file in the workspace has the private value"
        pf = tables.private_dir(org) / "orders.json"
        assert pf.exists() and not pf.is_relative_to(org.root.resolve())
        email_id = tables.get_column(t, "email")["id"]
        assert json.loads(pf.read_text(encoding="utf-8"))[ann["id"]] == {email_id: SECRET_EMAIL}, "keyed by column id"
        assert tables.Store(org.meta, tables.private_dir(org)).tables["orders"]["rows"][0]["values"]["email"] == SECRET_EMAIL
        # Not private any more: the value moves into the table file; private again: back out.
        tables.edit_column(org, "orders", "email", private=False)
        assert SECRET_EMAIL in table_file.read_text(encoding="utf-8") and ann["id"] not in pf.read_text(encoding="utf-8")
        tables.edit_column(org, "orders", "email", private=True)
        assert SECRET_EMAIL not in table_file.read_text(encoding="utf-8")
        assert tables.Store(org.meta, tables.private_dir(org)).tables["orders"]["rows"][0]["values"]["email"] == SECRET_EMAIL
        tables.delete(org, "orders")
        assert not pf.exists() and list((pf.parent / "deleted").glob("orders-*.json"))
        await org.stop()
    run(go())


FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
open(os.environ["FAKE_LOG"], "a").write(json.dumps({"argv": sys.argv[1:]}) + "\n")
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done", "total_cost_usd": 0}), flush=True)
'''


def test_claude_code_workers_cant_read_workforce_files(tmp_path, monkeypatch):
    from conftest import fake_program, wait_for
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_LOG", str(log))

    async def go():
        cfg = make_cfg(tmp_path)
        cfg["tiers"]["coder"]["provider"] = "claude_code"
        cfg["claude_code"]["bin"] = fake_program(tmp_path / "claude", FAKE_CLAUDE)
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="coder", title="Engineer", specialty="", parent_id=ceo.id, by="human")
        t = org.assign(by="human", assignee_id=w.id, title="Build", instructions="Build it.")
        assert await wait_for(lambda: t.status == "done", timeout=20), t.status
        await org.stop()
    run(go())
    argv = json.loads(log.read_text().splitlines()[0])["argv"]
    deny = argv[argv.index("--disallowedTools") + 1].split(",")
    assert {"Read(./.workforce/**)", "Edit(./.workforce/**)", "Write(./.workforce/**)"} <= set(deny)


def test_csv_import_keeps_digits_and_lets_the_boss_pick_types(tmp_path):
    async def go():
        org, _, _ = await _org(tmp_path)
        csv_text = ("order,phone,zip,card,qty,price,status\n"
                    "1,+15551234567,007,1234567890123456789,3,9.99,open\n"
                    "2,+15559876543,010,9876543210987654321,4,10.50,done\n")
        p = tables.import_preview(org, "Sales", csv_text)
        types = {c["name"]: c["type"] for c in p["columns"]}
        assert types == {"order": "number", "phone": "text", "zip": "text", "card": "text", "qty": "number",
                         "price": "number", "status": "text"}, "+, leading 0 and over 15 digits stay text"
        assert p["guessed"] == types
        assert p["sample"][0]["card"] == "1234567890123456789" and p["sample"][0]["zip"] == "007"
        # The boss changes the guesses in the preview before confirming.
        p = tables.import_preview(org, "Sales", csv_text, types={"status": "choice", "order": "text", "card": "number"})
        cols = {c["name"]: c for c in p["columns"]}
        assert cols["status"]["type"] == "choice" and cols["status"]["options"] == ["open", "done"]
        assert cols["order"]["type"] == "text" and p["sample"][0]["order"] == "1"
        assert p["sample"][0]["card"] == "1234567890123456789", "a long number keeps every digit"
        with pytest.raises(OrgError, match="Unknown column type"):
            tables.import_preview(org, "Sales", csv_text, types={"status": "colour"})
        tables.import_confirm(org, p["token"])
        t = tables.get(org, "Sales")
        assert t["rows"][1]["values"]["card"] == "9876543210987654321"
        assert [r["values"]["order"] for r in tables.query(org, "Sales", sort="-card")[1]] == ["2", "1"], \
            "long numbers still sort as numbers"
        assert tables.query(org, "Sales", "card>5000000000000000000")[2] == 1
        # Numbers in general: exact, or kept as their digits.
        col = {"name": "n", "type": "number"}
        assert tables.coerce(col, "0.1") == 0.1 and tables.coerce(col, "12345678901234567") == "12345678901234567"
        assert tables.coerce(col, "0.12345678901234567891") == "0.12345678901234567891"
        assert tables.coerce(col, 2 ** 60) == str(2 ** 60) and tables.coerce(col, 7.0) == 7
        await org.stop()
    run(go())


def test_decimal_comma_is_refused_and_thousands_commas_are_read():
    col = {"name": "price", "type": "number"}
    assert tables.coerce(col, "1,234") == 1234 and tables.coerce(col, "1,234.56") == 1234.56
    assert tables.coerce(col, "-12,345,678") == -12345678
    for bad in ("1,5", "1,23", "12,3456", "1,234,5", ",5"):
        with pytest.raises(OrgError, match="Use a dot for decimals"):
            tables.coerce(col, bad)


def test_column_names_with_a_slash_are_refused_and_old_ones_renamed(tmp_path):
    async def go():
        org, _, _ = await _org(tmp_path)
        with pytest.raises(OrgError, match="can't contain /"):
            tables.parse_columns("in/out")
        with pytest.raises(OrgError, match="can't contain /"):
            tables.create(org, "x", [{"name": "a/b"}])
        p = tables.import_preview(org, "New", "in/out,qty\nyes,1\n")
        assert [c["name"] for c in p["columns"]] == ["in out", "qty"]
        # A table saved before / was forbidden still loads, with the column renamed and its values kept.
        d = org.meta / "tables"
        d.mkdir(exist_ok=True)
        (d / "old.json").write_text(json.dumps({"name": "old", "columns": [{"name": "in/out", "type": "text"}],
                                                "rows": [{"id": "rw_1", "values": {"in/out": "kept"}}]}), encoding="utf-8")
        t = tables.Store(org.meta).tables["old"]
        assert t["columns"][0]["name"] == "in out" and t["rows"][0]["values"] == {"in out": "kept"}
        await org.stop()
    run(go())


def test_api_columns_by_name_and_failed_saves_roll_back_with_503(tmp_path, monkeypatch):
    from workforce.server import create_app
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        org = c.app.state.org
        assert c.post("/api/tables", json={"name": "jobs", "columns": "title, due date:date, notes"}).status_code == 200
        assert c.post("/api/tables/jobs/columns", json={"name": "a/b"}).status_code == 400
        assert c.patch("/api/tables/jobs/columns/due date", json={"name": "due"}).status_code == 200
        rid = c.post("/api/tables/jobs/rows", json={"fields": {"title": "First", "notes": "keep"}}).json()["id"]
        t = tables.get(org, "jobs")
        before = json.dumps(t)

        def disk_full(*a, **k):
            raise OSError(28, "No space left on device")
        with monkeypatch.context() as m:
            m.setattr(tables.os, "replace", disk_full)
            for method, url, body in [
                ("post", "/api/tables/jobs/rows", {"fields": {"title": "Second"}}),
                ("patch", f"/api/tables/jobs/rows/{rid}", {"fields": {"title": "Changed"}}),
                ("delete", f"/api/tables/jobs/rows/{rid}", None),
                ("post", "/api/tables/jobs/columns", {"name": "extra"}),
                ("patch", "/api/tables/jobs/columns/notes", {"name": "remarks", "private": True}),
                ("delete", "/api/tables/jobs/columns/notes", None),
                ("patch", "/api/tables/jobs", {"name": "work"}),
                ("post", "/api/tables", {"name": "other", "columns": "a"}),
            ]:
                r = getattr(c, method)(url, **({"json": body} if body is not None else {}))
                assert r.status_code == 503, (method, url, r.status_code, r.text)
                assert "No space left" in r.json()["detail"]
                assert json.dumps(t) == before, f"{method} {url} was undone in memory"
            pv = c.post("/api/tables/import/preview", json={"table": "jobs", "csv": "title\nZ\n"}).json()
            assert c.post("/api/tables/import/confirm", json={"token": pv["token"]}).status_code == 503
            assert json.dumps(t) == before
        assert tables.find(org, "other") is None
        assert c.get("/api/tables/jobs").json()["rows"] == 1


def test_tool_call_logs_mask_private_values(tmp_path):
    from workforce.providers.base import ToolCall

    async def go():
        org, ceo, _ = await _org(tmp_path)
        w = org.hire(kind="worker", tier="junior", title="Clerk", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[w.id].pause()
        _orders(org)
        r1 = await org.runtimes[w.id].exec_tool(ToolCall("c1", "table_add_row", {
            "table": "orders", "fields": {"customer": "Dee", "EMAIL": "dee.secret@example.com"}}))
        r2 = await org.runtimes[ceo.id].exec_tool(ToolCall("c2", "table_update_row", {
            "table": "orders", "row_id": tables.get(org, "orders")["rows"][0]["id"],
            "fields": '{"email": "ann.new.secret@example.com"}'}))
        r3 = await org.runtimes[ceo.id].exec_tool(ToolCall("c3", "table_query", {"table": "orders"}))
        assert "ann.new.secret" in json.dumps(r3), "the leader itself still sees the value"
        logs = json.dumps([e.to_dict() for a in (w, ceo) for e in a.log])
        for secret in ("dee.secret", "ann.new.secret", SECRET_EMAIL):
            assert secret not in logs, secret
        assert "Dee" in logs and tables.MASK in logs
        org.save_state()
        assert "ann.new.secret" not in (org.meta / "state.json").read_text(encoding="utf-8")
        assert "ann.new.secret" not in (org.meta / "events-recent.jsonl").read_text(encoding="utf-8")
        assert r1 and r2
        await org.stop()
    run(go())


def test_name_lookup_prefers_the_exact_name(tmp_path):
    async def go():
        org, _, _ = await _org(tmp_path)
        a = tables.create(org, "Leads", "name")
        b = tables.create(org, "leads!", "name")        # a different name with the same slug
        assert (a["slug"], b["slug"]) == ("leads", "leads-2")
        assert tables.get(org, "leads!") is b and tables.get(org, "Leads") is a and tables.get(org, "leads") is a
        c = tables.create(org, "leads-2", "name")       # its name is b's slug: the name wins
        assert tables.get(org, "leads-2") is c and tables.get(org, b["id"]) is b
        with pytest.raises(OrgError, match="already a table"):
            tables.create(org, "LEADS!", "name")
        with pytest.raises(OrgError, match="already a table"):
            tables.update(org, "Leads", name="LEADS-2")
        await org.stop()
    run(go())


def test_where_quotes_and_thousands(tmp_path):
    async def go():
        org, _, _ = await _org(tmp_path)
        tables.create(org, "people", "customer, price:number, note")
        tables.add_row(org, "people", {"customer": "Smith, Jones", "price": 1500, "note": "Ann's pick"})
        tables.add_row(org, "people", {"customer": "Smith", "price": 900, "note": "a and b"})

        def names(where):
            return [r["values"]["customer"] for r in tables.query(org, "people", where)[1]]
        assert tables.split_where('customer="Smith, Jones", price>1,000') == ['customer="Smith, Jones"', "price>1,000"]
        assert names('customer="Smith, Jones"') == ["Smith, Jones"]
        assert names("customer='Smith, Jones' and price>1,000") == ["Smith, Jones"]
        assert names("price>1,000") == ["Smith, Jones"] and names("price<1,000") == ["Smith"]
        assert names("price>=900,customer=Smith") == ["Smith"]
        assert names("note~Ann's") == ["Smith, Jones"], "an apostrophe inside a value isn't a quote"
        assert names('note="a and b"') == ["Smith"]
        await org.stop()
    run(go())


def test_float_precision_in_export_and_type_changes(tmp_path):
    async def go():
        org, _, _ = await _org(tmp_path)
        tables.create(org, "m", "x:number")
        tables.add_row(org, "m", {"x": "1234567.123456789"})
        assert "1234567.123456789" in tables.export_csv(org, "m")
        tables.edit_column(org, "m", "x", type="text")
        assert tables.get(org, "m")["rows"][0]["values"]["x"] == "1234567.123456789"
        await org.stop()
    run(go())


def test_delete_and_save_take_locks_in_one_order(tmp_path):
    import threading
    import time as _time

    async def go():
        org, _, _ = await _org(tmp_path)
        tables.create(org, "a", "x")
        st = tables.store(org)
        done = []
        orig = st.save

        def slow_save(t):
            _time.sleep(0.05)      # a save holding the table's lock while another thread deletes the table
            orig(t)
        st.save = slow_save
        th = threading.Thread(target=lambda: (tables.add_row(org, "a", {"x": "1"}), done.append("add")))
        th.start()
        _time.sleep(0.01)
        tables.delete(org, "a")
        th.join(5)
        assert not th.is_alive() and done == ["add"], "no deadlock"
        await org.stop()
    run(go())


# ------------------------------------------------------------------ second review
HUGE = ["1e1000000", "1e5000", "-1e5000", "NaN", "nan", "inf", "-Infinity", "1e-5000"]


def test_huge_exponents_and_nan_are_refused_quickly(tmp_path):
    import time as _time

    async def go():
        org, ceo, _ = await _org(tmp_path)
        w = org.hire(kind="worker", tier="junior", title="Clerk", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[w.id].pause()
        tables.create(org, "m", "x:number, label")
        t0 = _time.monotonic()
        for bad in HUGE:
            with pytest.raises(OrgError, match="isn't a number we can store"):
                tables.coerce({"name": "x", "type": "number"}, bad)
            with pytest.raises(ToolError, match="isn't a number we can store"):
                await _call(org, w, "table_add_row", {"table": "m", "fields": {"x": bad}})
            with pytest.raises(OrgError, match="isn't a number we can store"):
                tables.query(org, "m", f"x>{bad}")
        for bad in (float("inf"), float("nan"), 1e300, 10 ** 200):
            with pytest.raises(OrgError, match="isn't a number we can store"):
                tables.coerce({"name": "x", "type": "number"}, bad)
        p = tables.import_preview(org, "fromcsv", "x,y\n1e1000000,1\n1e5000,2\nNaN,3\n")
        assert {c["name"]: c["type"] for c in p["columns"]} == {"x": "text", "y": "number"}
        p = tables.import_preview(org, "m", "x\n1e1000000\n5\n")
        assert p["count"] == 1 and p["error_count"] == 1 and "number we can store" in p["errors"][0]["error"]
        assert _time.monotonic() - t0 < 5, "no multi-second stall"
        assert tables.get(org, "m")["rows"] == []
        await org.stop()
    run(go())


def test_api_refuses_huge_numbers_with_400(tmp_path):
    from workforce.server import create_app
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        assert c.post("/api/tables", json={"name": "m", "columns": "x:number"}).status_code == 200
        for body in ['{"fields": {"x": "1e1000000"}}', '{"fields": {"x": "1e5000"}}', '{"fields": {"x": "NaN"}}',
                     '{"fields": {"x": 1e400}}', '{"fields": {"x": Infinity}}', '{"fields": {"x": ' + "9" * 200 + "}}"]:
            r = c.post("/api/tables/m/rows", content=body, headers={"Content-Type": "application/json"})
            assert r.status_code in (400, 422), (body[:40], r.status_code, r.text[:200])
        assert c.post("/api/tables/import/preview", json={"table": "new", "csv": "x\n1e1000000\n"}).status_code == 200
        assert c.get("/api/tables/m").json()["rows"] == 0


def _fail_table_writes(monkeypatch, slug, also_private_after=None):
    """_write_atomic that fails for the table file (and, optionally, for the private file after N good writes)."""
    real = tables._write_atomic
    seen = {"private": 0}

    def fake(path, text, what):
        if path.name == f"{slug}.json" and path.parent.name == "tables":
            raise tables.SaveError("Couldn't save table: disk full")
        if also_private_after is not None and path.parent.name != "tables":
            seen["private"] += 1
            if seen["private"] > also_private_after:
                raise tables.SaveError("Couldn't save the private file: disk full")
        return real(path, text, what)
    monkeypatch.setattr(tables, "_write_atomic", fake)


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_failed_table_writes_never_lose_private_values(tmp_path, monkeypatch, rollback_fails):
    async def go():
        org, _, _ = await _org(tmp_path)
        t, (ann, bob, _) = _orders(org)
        tables.update_row(org, "orders", bob["id"], {"email": "bob.private@example.com"})

        def reload():
            return tables.Store(org.meta, tables.private_dir(org)).tables["orders"]

        def emails(tt):
            return {r["id"]: r["values"].get("email") for r in tt["rows"]}
        want = emails(t)
        changes = [lambda: tables.delete_row(org, "orders", ann["id"]),
                   lambda: tables.edit_column(org, "orders", "email", private=False),
                   lambda: tables.edit_column(org, "orders", "email", name="contact"),
                   lambda: tables.update_row(org, "orders", bob["id"], {"email": "bob.newer@example.com"})]
        for change in changes:
            with monkeypatch.context() as m:
                _fail_table_writes(m, "orders", also_private_after=1 if rollback_fails else None)
                with pytest.raises(tables.SaveError):
                    change()
            assert emails(t) == want, "memory is rolled back"
            got = emails(reload())
            assert all(got[k] in (v, "bob.newer@example.com") for k, v in want.items()), got
            assert got[ann["id"]] == SECRET_EMAIL, "no value is lost"
        # Renaming works and keeps the values: they're keyed by the column's id.
        tables.edit_column(org, "orders", "email", name="contact")
        assert {r["id"]: r["values"].get("contact") for r in reload()["rows"]}[ann["id"]] == SECRET_EMAIL
        assert SECRET_EMAIL not in (org.meta / "tables" / "orders.json").read_text(encoding="utf-8")
        await org.stop()
    run(go())


def test_a_cleared_private_cell_stays_cleared_even_if_the_prune_is_lost(tmp_path, monkeypatch):
    async def go():
        org, _, _ = await _org(tmp_path)
        t, (ann, _, _) = _orders(org)
        real = tables._write_atomic

        def no_prune(path, text, what):   # the union and table writes work; the prune (dropping the email) is lost
            if path.parent.name != "tables" and SECRET_EMAIL not in text:
                raise tables.SaveError("crash before the prune")
            return real(path, text, what)
        with monkeypatch.context() as m:
            m.setattr(tables, "_write_atomic", no_prune)
            try:
                tables.update_row(org, "orders", ann["id"], {"email": ""})
            except tables.SaveError:
                pass
        assert SECRET_EMAIL in tables.private_dir(org).joinpath("orders.json").read_text(encoding="utf-8")
        again = tables.Store(org.meta, tables.private_dir(org)).tables["orders"]
        assert not {r["id"]: r["values"] for r in again["rows"]}[ann["id"]].get("email"), "the erased email stays erased"
        assert SECRET_EMAIL not in tables.private_dir(org).joinpath("orders.json").read_text(encoding="utf-8"), \
            "and the next load prunes it"
        await org.stop()
    run(go())


def test_old_files_with_plain_private_values_are_migrated(tmp_path):
    async def go():
        org, _, _ = await _org(tmp_path)
        d = org.meta / "tables"
        (d / "deleted").mkdir(parents=True)
        old = {"name": "crm", "columns": [{"name": "who", "type": "text"}, {"name": "email", "type": "text", "private": True},
                                          {"name": "phone", "type": "text", "private": True}],
               "rows": [{"id": "rw_a1", "values": {"who": "Ann", "email": "ann.plain@example.com", "phone": "(private)"}},
                        {"id": "rw_b2", "values": {"who": "Bob", "email": "(private)", "phone": "(private)"}}]}
        (d / "crm.json").write_text(json.dumps(old), encoding="utf-8")
        priv = tables.private_dir(org)
        priv.mkdir(parents=True)
        # An older private file keyed by column name.
        (priv / "crm.json").write_text(json.dumps({"rw_b2": {"email": "bob.byname@example.com", "phone": "555"}}),
                                       encoding="utf-8")
        (d / "deleted" / "gone-1.json").write_text(json.dumps({**old, "name": "gone"}), encoding="utf-8")
        t = tables.Store(org.meta, priv).tables["crm"]
        vals = {r["id"]: r["values"] for r in t["rows"]}
        assert vals["rw_a1"]["email"] == "ann.plain@example.com" and vals["rw_b2"]["email"] == "bob.byname@example.com"
        assert vals["rw_b2"]["phone"] == "555" and "phone" not in vals["rw_a1"], "the placeholder isn't a value"
        workspace = _files_text(org.root)
        assert "ann.plain" not in workspace and "bob.byname" not in workspace, "plain values left the workspace"
        saved = json.loads((priv / "crm.json").read_text(encoding="utf-8"))
        ids = {c["name"]: c["id"] for c in t["columns"]}
        assert saved["rw_b2"] == {ids["email"]: "bob.byname@example.com", ids["phone"]: "555"}, "now keyed by id"
        assert "ann.plain" in (priv / "deleted" / "gone-1.json").read_text(encoding="utf-8")
        again = tables.Store(org.meta, priv).tables["crm"]
        assert {r["id"]: r["values"] for r in again["rows"]} == vals and again["columns"] == t["columns"]
        await org.stop()
    run(go())


def test_private_values_never_echoed_and_logs_fail_closed(tmp_path):
    async def go():
        org, _, _ = await _org(tmp_path)
        tables.create(org, "staff", "name, salary:number:private, level:choice(a|b):private")
        for fields in ({"salary": "lots-secret-99"}, {"level": "zz-secret"}):
            with pytest.raises(OrgError) as e:
                tables.add_row(org, "staff", fields)
            assert "secret" not in str(e.value) and "Invalid value for" in str(e.value)
        assert "a, b" in str(pytest.raises(OrgError, tables.add_row, org, "staff", {"level": "zz-secret"}).value)
        masked = tables.log_args(org, "table_add_row", {"table": "nope", "fields": {"salary": "123", "x": "y"}})
        assert masked["fields"] == {"salary": tables.MASK, "x": tables.MASK}, "unknown table: every field masked"
        masked = tables.log_args(org, "table_add_row", {"table": "staff", "fields": {"name": "Ann", "salary": 5,
                                                                                    "typo": "z"}})
        assert masked["fields"] == {"name": "Ann", "salary": tables.MASK, "typo": tables.MASK}
        with pytest.raises(OrgError, match="quote a value"):
            tables.query(org, "staff", "name=Smith and Jones")
        await org.stop()
    run(go())
