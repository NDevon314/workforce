"""Records tables (see tables.py): leaders and workers read and write rows; only leaders make tables.

Tools tagged `needs_tables` are left out of the model's tool list until the business has a table, so a small local
model's prompt doesn't carry them for nothing. Workers see private columns as "(private)"."""
from __future__ import annotations

from .base import I, S, ToolError, make_registry

TABLE_TOOLS, tool = make_registry()
NEEDS = {"needs_tables"}
TABLE = S("Table name, e.g. orders.")
FIELDS = {"type": "object", "description": "Column values, e.g. {\"customer\": \"Ann\", \"price\": 120, \"due\": \"2026-12-31\"}."}


def _org_err(fn):
    async def wrapped(rt, args):
        from ..org import OrgError
        try:
            return await fn(rt, args)
        except OrgError as e:
            raise ToolError(str(e))
    wrapped.__name__ = fn.__name__
    return wrapped


def _reveal(rt) -> bool:
    """Leaders see private columns; workers get them masked."""
    return rt.agent.kind != "worker"


def _log_masked(rt, text: str) -> None:
    """What the activity log keeps instead of a leader's result: the same answer with private values masked (the log
    is shown live, saved in state.json and quoted in handoff notes)."""
    if _reveal(rt):
        rt.result_for_log = text


@tool("table_list", "List the business's record tables: columns, types and row counts.", tags=NEEDS)
@_org_err
async def table_list(rt, args):
    from .. import tables
    return tables.list_text(rt.org)


@tool("table_query",
      "Read rows from a record table (orders, leads, manifests). Keep records in tables, not markdown lists.",
      {"table": TABLE,
       "where": S("Optional filters, comma-separated: status=open, price>100, due<2026-12-31, name~smith (contains)."),
       "sort": S("Optional column to sort by; -column for descending, e.g. -price."),
       "limit": I("Rows, 1-50 (default 20)."),
       "columns": S("Optional: only these columns, comma-separated.")},
      ["table"], tags=NEEDS)
@_org_err
async def table_query(rt, args):
    from .. import tables
    try:
        limit = int(args.get("limit") or tables.QUERY_DEFAULT)
    except (TypeError, ValueError):
        raise ToolError("limit is a number from 1 to 50.")
    limit = max(1, min(limit, tables.QUERY_LIMIT))
    reveal = _reveal(rt)
    t, rows, matched = tables.query(rt.org, args.get("table"), where=args.get("where") or None,
                                    sort=args.get("sort") or None, limit=limit, reveal=reveal)
    cols = args.get("columns") or None
    _log_masked(rt, tables.render(t, rows, matched, False, columns=cols))
    return tables.render(t, rows, matched, reveal, columns=cols)


@tool("table_add_row", "Add a record to a table.", {"table": TABLE, "fields": FIELDS}, ["table", "fields"], tags=NEEDS)
@_org_err
async def table_add_row(rt, args):
    from .. import tables
    r = tables.add_row(rt.org, args.get("table"), args.get("fields"), by=rt.agent.id)
    t = tables.get(rt.org, args.get("table"))
    _log_masked(rt, f"Added row {r['id']} to {t['name']}: {tables.row_text(t, r, False)}")
    return f"Added row {r['id']} to {t['name']}: {tables.row_text(t, r, _reveal(rt))}"


@tool("table_update_row", "Change some fields of a record. An empty value clears a cell.",
      {"table": TABLE, "row_id": S("Row id (rw_...), from table_query."), "fields": FIELDS},
      ["table", "row_id", "fields"], tags=NEEDS)
@_org_err
async def table_update_row(rt, args):
    from .. import tables
    r = tables.update_row(rt.org, args.get("table"), args.get("row_id"), args.get("fields"), by=rt.agent.id)
    t = tables.get(rt.org, args.get("table"))
    _log_masked(rt, f"Updated row {r['id']} in {t['name']}: {tables.row_text(t, r, False)}")
    return f"Updated row {r['id']} in {t['name']}: {tables.row_text(t, r, _reveal(rt))}"


@tool("table_create",
      "Make a table for business records (orders, leads, a page manifest) instead of a markdown list.",
      {"name": S("Table name, e.g. orders."),
       "columns": S("Comma-separated name:type. Types: text, number, date, bool, choice(a|b), link (a workspace "
                    "file). Add :private to hide a column from workers. E.g. 'customer, price:number, "
                    "status:choice(open|done), due:date, email:text:private'.")},
      ["name", "columns"])
@_org_err
async def table_create(rt, args):
    from .. import tables
    if rt.agent.kind == "worker":
        raise ToolError("Only leaders make tables. Ask your manager for one.")
    t = tables.create(rt.org, args.get("name"), args.get("columns"), by=rt.agent.id)
    return (f"Made table {t['name']}: " + ", ".join(tables.describe_column(c) for c in t["columns"])
            + ". Add rows with table_add_row.")
