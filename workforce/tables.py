"""Records tables: a structured place for business records (orders, leads, a colouring book's page manifest), so
agents stop keeping ad-hoc markdown lists.

A table is one JSON file, `.workforce/tables/<slug>.json` (kept out of state.json, which is rewritten often):

    {id, slug, name, description, columns, rows, created_ts, updated_ts, by}

- a column is {name, type, options, private}. Types: text, number, date (YYYY-MM-DD), bool, choice (one of `options`)
  and link (a workspace file path, checked like every agent path: inside the workspace, never .workforce).
- a row is {id, values, created_ts, updated_ts, created_by, updated_by}; `values` holds only the cells that are set.

Every write goes to a temporary file, then `os.replace`, under a per-table lock. Caps: MAX_TABLES tables, MAX_ROWS rows
per table, MAX_CELL characters per cell.

Privacy: a column marked `private` (a customer's email) is masked as "(private)" in the tool output a worker gets;
leaders see it. Private values never go into the feed, the audit log, dashboard events or company search. The boss
sees everything in the Tables view and the CSV export.

Agents: table_list, table_query, table_add_row and table_update_row for leaders and workers (offered only once the
business has a table, to keep small local prompts small), table_create for leaders. The boss does everything else
(columns, deleting, CSV import and export) in the dashboard.
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
import json
import math
import os
import re
import secrets as _secrets
import threading
import time
from pathlib import Path

from .models import OrgError, new_id
from .secrets import redact

TYPES = ["text", "number", "date", "bool", "choice", "link"]
TYPE_ALIASES = {"string": "text", "str": "text", "url": "text", "email": "text", "int": "number",
                "integer": "number", "float": "number", "decimal": "number", "money": "number", "price": "number",
                "currency": "number", "numeric": "number", "num": "number", "boolean": "bool", "checkbox": "bool",
                "yesno": "bool", "select": "choice", "enum": "choice", "option": "choice", "options": "choice",
                "status": "choice", "file": "link", "path": "link"}
MAX_TABLES = 50
MAX_ROWS = 5000
MAX_CELL = 2000
MAX_COLUMNS = 30
MAX_NAME = 60
MAX_COL_NAME = 40
MAX_OPTIONS = 50
MAX_OPTION = 60
MAX_DESC = 300
QUERY_LIMIT = 50             # rows an agent gets at most
QUERY_DEFAULT = 20
OUT_CHARS = 4000             # a tool result stays about 1k tokens: fits beside a 16k-context local model's briefing
OUT_CELL = 60                # characters of one cell in a tool result
PROMPT_TABLES = 8            # tables named in a leader's briefing line
MAX_IMPORT_CHARS = 5_000_000
IMPORT_TTL_S = 1800          # a CSV preview waits this long for the boss's Confirm
MAX_PENDING = 5
MASK = "(private)"
DIR = "tables"
RESERVED = {"id", "created", "updated", "created_by", "updated_by", "created_ts", "updated_ts"}
BAD_NAME_CHARS = set('=<>!~,;:|()"')
TRUE = {"true", "yes", "y", "1", "x", "on", "t", "done", "checked", "✓", "✔"}
FALSE = {"false", "no", "n", "0", "off", "f", "unchecked", "-"}
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _err(msg: str) -> OrgError:
    return OrgError(msg)


def _one(s, n: int) -> str:
    return " ".join(str(s or "").split())[:n]


# ------------------------------------------------------------------ the store (one per business)
class Store:
    """The tables of one business, loaded from disk once and kept in memory. Changes are saved file by file."""

    def __init__(self, meta: Path):
        self.dir = Path(meta) / DIR
        self.tables: dict[str, dict] = {}            # slug -> table
        self.lock = threading.RLock()                # creating, renaming or deleting tables
        self._locks: dict[str, threading.RLock] = {}
        self.pending: dict[str, dict] = {}           # CSV import previews waiting for the boss's Confirm
        self.load()

    def load(self) -> None:
        self.tables = {}
        if not self.dir.is_dir():
            return
        for p in sorted(self.dir.glob("*.json")):
            if len(self.tables) >= MAX_TABLES:
                break
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            t = normalize(raw, p.stem) if isinstance(raw, dict) else None
            if t and t["slug"] not in self.tables:
                self.tables[t["slug"]] = t

    def lock_for(self, slug: str) -> threading.RLock:
        with self.lock:
            return self._locks.setdefault(slug, threading.RLock())

    def save(self, t: dict) -> None:
        """Atomic: the whole table to a temporary file, then os.replace over the old one."""
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"{t['slug']}.json"
        tmp = self.dir / f"{t['slug']}.json.tmp"
        with self.lock_for(t["slug"]):
            tmp.write_text(json.dumps(t, ensure_ascii=False, default=str), encoding="utf-8")
            for attempt in range(5):     # Windows: a virus scanner or indexer can hold the file for a moment
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    if attempt == 4:
                        raise _err(f"Couldn't save table {t['name']}: the file is busy. Try again.")
                    time.sleep(0.05)

    def remove_file(self, t: dict) -> None:
        """A deleted table's file moves to tables/deleted/ (not loaded), so a mistake can be undone by hand."""
        path = self.dir / f"{t['slug']}.json"
        if not path.exists():
            return
        trash = self.dir / "deleted"
        trash.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(path, trash / f"{t['slug']}-{int(time.time())}.json")
        except OSError:
            path.unlink(missing_ok=True)


def store(org) -> Store:
    st = getattr(org, "_tables", None)
    if st is None or st.dir != Path(org.meta) / DIR:
        st = Store(org.meta)
        org._tables = st
    return st


def count(org) -> int:
    return len(store(org).tables)


def all_tables(org) -> list[dict]:
    return sorted(store(org).tables.values(), key=lambda t: t["created_ts"])


def _emit(org, t: dict | None, slug: str = "") -> None:
    """Tell the dashboard a table changed. Names and counts only: never a cell (no private value reaches events.jsonl)."""
    org.bus.emit("tables", {"table": t["slug"] if t else slug, "rows": len(t["rows"]) if t else 0,
                            "count": count(org)})


# ------------------------------------------------------------------ columns
def _clean_table_name(name) -> str:
    n = _one(name, MAX_NAME + 1)
    if not n:
        raise _err("A table needs a name, e.g. 'orders' or 'leads'.")
    if len(n) > MAX_NAME:
        raise _err(f"Table names are at most {MAX_NAME} characters.")
    return redact(n)


def _clean_col_name(name) -> str:
    n = _one(name, MAX_COL_NAME + 1)
    if not n:
        raise _err("Every column needs a name.")
    if len(n) > MAX_COL_NAME:
        raise _err(f"Column names are at most {MAX_COL_NAME} characters: '{n[:MAX_COL_NAME]}…'.")
    bad = sorted(BAD_NAME_CHARS & set(n))
    if bad:
        raise _err(f"Column name '{n}' can't contain {' '.join(bad)}. Use letters, numbers, spaces, _ or -.")
    if n.lower() in RESERVED:
        raise _err(f"'{n}' is used by every row already (id, created, updated). Pick another column name.")
    return n


def _split_top(s: str, seps: str = ",\n") -> list[str]:
    """Split on commas or newlines outside parentheses: 'a, b:choice(x, y)' -> ['a', 'b:choice(x, y)']."""
    out, cur, depth = [], [], 0
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch in seps and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [x.strip() for x in out if x.strip()]


def _options(raw) -> list[str]:
    if isinstance(raw, str):
        raw = re.split(r"[|,/]" if "|" in raw or "," in raw else r"\s*/\s*", raw)
    out: list[str] = []
    for o in raw if isinstance(raw, (list, tuple)) else []:
        o = _one(o, MAX_OPTION + 1)
        if not o:
            continue
        if len(o) > MAX_OPTION:
            raise _err(f"Choice options are at most {MAX_OPTION} characters: '{o[:MAX_OPTION]}…'.")
        if o.lower() not in {x.lower() for x in out}:
            out.append(o)
    if len(out) > MAX_OPTIONS:
        raise _err(f"A choice column has at most {MAX_OPTIONS} options.")
    return out


def _clean_type(t) -> str:
    t = str(t or "text").strip().lower().replace(" ", "").replace("-", "").replace("_", "")
    t = TYPE_ALIASES.get(t, t)
    if t not in TYPES:
        raise _err(f"Unknown column type '{t}'. Types: {', '.join(TYPES)}.")
    return t


def parse_column(c) -> dict:
    """A column from {name, type, options, private} or from text: 'price:number', 'status:choice(open|done)',
    'email:text:private'."""
    if isinstance(c, str):
        parts = [p.strip() for p in _split_top(c, ":")]
        if not parts:
            raise _err("Empty column.")
        name, typ, opts, private = parts[0], "text", None, False
        for p in parts[1:]:
            if p.lower() in ("private", "secret", "hidden"):
                private = True
                continue
            m = re.fullmatch(r"([A-Za-z_ -]+)\s*(?:\((.*)\))?", p, re.S)
            if not m:
                raise _err(f"Can't read column type '{p}' in '{c}'. Write it like 'status:choice(open|done)'.")
            typ, opts = m.group(1), m.group(2)
        c = {"name": name, "type": typ, "options": opts, "private": private}
    if not isinstance(c, dict):
        raise _err("A column is 'name:type' or {\"name\": ..., \"type\": ...}.")
    col = {"name": _clean_col_name(c.get("name")), "type": _clean_type(c.get("type")), "options": [],
           "private": bool(c.get("private"))}
    if col["type"] == "choice":
        col["options"] = _options(c.get("options") or [])
        if not col["options"]:
            raise _err(f"Choice column '{col['name']}' needs its options, e.g. {col['name']}:choice(open|done).")
    return col


def parse_columns(raw) -> list[dict]:
    if isinstance(raw, str):
        raw = raw.strip()
        if raw.startswith("["):
            try:
                raw = json.loads(raw)
            except ValueError:
                pass
        if isinstance(raw, str):
            raw = _split_top(raw)
    if not isinstance(raw, (list, tuple)) or not raw:
        raise _err("Give the columns, e.g. 'customer, price:number, status:choice(open|done), due:date'.")
    cols = [parse_column(c) for c in raw]
    _no_dupes(cols)
    if len(cols) > MAX_COLUMNS:
        raise _err(f"A table has at most {MAX_COLUMNS} columns.")
    return cols


def _no_dupes(cols: list[dict]) -> None:
    seen: set[str] = set()
    for c in cols:
        if c["name"].lower() in seen:
            raise _err(f"Two columns are called '{c['name']}'.")
        seen.add(c["name"].lower())


def describe_column(c: dict) -> str:
    """'price (number)', 'status (choice: open|done)', 'email (text, private)'."""
    bits = [c["type"] + (": " + "|".join(c["options"]) if c["type"] == "choice" else "")]
    if c.get("private"):
        bits.append("private")
    return f"{c['name']} ({', '.join(bits)})"


def get_column(t: dict, name: str) -> dict:
    key = _one(name, MAX_COL_NAME + 10).lower()
    for c in t["columns"]:
        if c["name"].lower() == key:
            return c
    raise _err(f"Table {t['name']} has no column '{_one(name, 60)}'. Columns: "
               f"{', '.join(c['name'] for c in t['columns'])}.")


# ------------------------------------------------------------------ values
def _number(v, col: str):
    if isinstance(v, bool):
        raise _err(f"{col} is a number column, not yes/no.")
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        s = str(v).strip().replace(",", "").replace(" ", "")
        s = s[1:] if s[:1] in ("$", "£", "€") else s
        s = s[:-1] if s.endswith("%") else s
        try:
            f = float(s)
        except ValueError:
            raise _err(f"{col} is a number column: '{_one(v, 60)}' isn't a number.")
    if not math.isfinite(f):
        raise _err(f"{col} is a number column: '{_one(v, 60)}' isn't a number.")
    return int(f) if f == int(f) and abs(f) < 1e15 else f


def _date(v, col: str) -> str:
    s = str(v).strip()
    try:
        return _dt.date.fromisoformat(s[:10]).isoformat()
    except ValueError:
        raise _err(f"{col} is a date column: '{_one(s, 60)}' isn't a date. Use YYYY-MM-DD, e.g. 2026-12-31.")


def _bool(v, col: str) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    s = str(v).strip().lower()
    if s in TRUE:
        return True
    if s in FALSE:
        return False
    raise _err(f"{col} is a yes/no column: use yes or no, not '{_one(v, 60)}'.")


def coerce(col: dict, v, root=None):
    """A cell value checked against its column's type. None (or empty text) clears the cell."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, (list, dict)):
        raise _err(f"{col['name']} takes one value, not a list or an object.")
    name, t = col["name"], col["type"]
    if isinstance(v, str) and len(v) > MAX_CELL:
        raise _err(f"The value for {name} is {len(v):,} characters; a cell holds at most {MAX_CELL:,}.")
    if t == "number":
        return _number(v, name)
    if t == "date":
        return _date(v, name)
    if t == "bool":
        return _bool(v, name)
    s = str(v).strip()
    if len(s) > MAX_CELL:
        raise _err(f"The value for {name} is {len(s):,} characters; a cell holds at most {MAX_CELL:,}.")
    if t == "choice":
        for o in col["options"]:
            if o.lower() == s.lower():
                return o
        raise _err(f"{name} must be one of: {', '.join(col['options'])} (not '{_one(s, 60)}').")
    if t == "link":
        if root is None:
            return s.replace("\\", "/")
        from .tools.base import ToolError, safe_path
        try:
            p = safe_path(Path(root), s)
        except ToolError as e:
            raise _err(f"{name} links to a workspace file: {e}")
        return p.relative_to(Path(root).resolve()).as_posix()
    return redact(s)


def text_of(v) -> str:
    """A cell as plain text (CSV, search, type conversion)."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return f"{v:.10g}"
    return str(v)


def _shown(col: dict, v, reveal: bool) -> str:
    if col.get("private") and not reveal:
        return MASK
    return text_of(v)


def masked(t: dict, values: dict) -> dict:
    """Values for the audit log: private cells replaced by (private)."""
    out = {}
    for k, v in values.items():
        col = next((c for c in t["columns"] if c["name"] == k), None)
        out[k] = MASK if col and col.get("private") else v
    return out


def row_label(t: dict, row: dict) -> str:
    """A short name for a row: its first non-private value (never a private one)."""
    for c in t["columns"]:
        if not c.get("private"):
            v = row["values"].get(c["name"])
            if v not in (None, ""):
                return _one(text_of(v), 80)
    return row["id"]


# ------------------------------------------------------------------ load and normalize
def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "table"


def normalize(raw: dict, slug: str = "") -> dict | None:
    """A saved table with every field, so tables from any version load. None when it can't be read at all."""
    now = time.time()
    name = _one(raw.get("name"), MAX_NAME)
    if not name:
        return None
    cols = []
    for c in raw.get("columns") or []:
        try:
            col = parse_column(c)
        except OrgError:
            continue
        if col["name"].lower() not in {x["name"].lower() for x in cols}:
            cols.append(col)
    names = {c["name"] for c in cols}
    rows = []
    for r in raw.get("rows") or []:
        if not isinstance(r, dict) or not isinstance(r.get("values"), dict):
            continue
        rows.append({"id": str(r.get("id") or new_id("rw")),
                     "values": {k: v for k, v in r["values"].items() if k in names and v is not None},
                     "created_ts": float(r.get("created_ts") or now), "updated_ts": float(r.get("updated_ts") or now),
                     "created_by": str(r.get("created_by") or "human"), "updated_by": str(r.get("updated_by") or "human")})
    return {"id": str(raw.get("id") or new_id("tb")), "slug": _slugify(str(raw.get("slug") or slug or name)),
            "name": name, "description": _one(raw.get("description"), MAX_DESC), "columns": cols[:MAX_COLUMNS],
            "rows": rows[:MAX_ROWS], "created_ts": float(raw.get("created_ts") or now),
            "updated_ts": float(raw.get("updated_ts") or now), "by": str(raw.get("by") or "human")}


# ------------------------------------------------------------------ tables
def find(org, ref) -> dict | None:
    """A table by slug, name or id (case-insensitive)."""
    key = _one(ref, MAX_NAME + 10).lower()
    if not key:
        return None
    st = store(org)
    t = st.tables.get(key)
    if t:
        return t
    for t in st.tables.values():
        if key in (t["name"].lower(), t["id"].lower(), t["slug"]):
            return t
    return st.tables.get(_slugify(key))


def get(org, ref) -> dict:
    t = find(org, ref)
    if not t:
        names = ", ".join(t["name"] for t in all_tables(org)[:20]) or "none yet"
        raise _err(f"No table '{_one(ref, 60)}'. Tables: {names}.")
    return t


def create(org, name: str, columns, by: str = "human", description: str = "") -> dict:
    name = _clean_table_name(name)
    cols = parse_columns(columns)
    st = store(org)
    with st.lock:
        if find(org, name) and find(org, name)["name"].lower() == name.lower():
            raise _err(f"There is already a table called '{name}'.")
        if len(st.tables) >= MAX_TABLES:
            raise _err(f"This business already has {MAX_TABLES} tables. Delete one first.")
        slug, base, n = _slugify(name), _slugify(name), 2
        while slug in st.tables or (st.dir / f"{slug}.json").exists():
            slug = f"{base[:36]}-{n}"
            n += 1
        now = time.time()
        t = {"id": new_id("tb"), "slug": slug, "name": name, "description": redact(_one(description, MAX_DESC)),
             "columns": cols, "rows": [], "created_ts": now, "updated_ts": now, "by": by}
        st.save(t)
        st.tables[slug] = t
    org.audit(by, "table_create", t["id"], {"name": name, "columns": [describe_column(c) for c in cols]})
    if by not in ("human", "system"):
        org._feed("system", f"{org.name_of(by)} made a table: {name} ({', '.join(c['name'] for c in cols)})",
                  from_id=by)
    _emit(org, t)
    return t


def update(org, ref, *, by: str = "human", name=None, description=None) -> dict:
    t = get(org, ref)
    st = store(org)
    with st.lock_for(t["slug"]):
        before = {"name": t["name"], "description": t["description"]}
        if name is not None:
            name = _clean_table_name(name)
            other = find(org, name)
            if other and other is not t and other["name"].lower() == name.lower():
                raise _err(f"There is already a table called '{name}'.")
            t["name"] = name
        if description is not None:
            t["description"] = redact(_one(description, MAX_DESC))
        t["updated_ts"] = time.time()
        st.save(t)
    after = {"name": t["name"], "description": t["description"]}
    org.audit(by, "table_edit", t["id"], {"before": {k: v for k, v in before.items() if after[k] != v},
                                          "after": {k: v for k, v in after.items() if before[k] != v}})
    _emit(org, t)
    return t


def delete(org, ref, by: str = "human") -> None:
    t = get(org, ref)
    st = store(org)
    org.audit(by, "table_delete", t["id"], {"name": t["name"], "rows": len(t["rows"])})   # first: names the table
    with st.lock:
        with st.lock_for(t["slug"]):
            st.remove_file(t)
            st.tables.pop(t["slug"], None)
    _emit(org, None, t["slug"])


def add_column(org, ref, column, by: str = "human") -> dict:
    t = get(org, ref)
    col = parse_column(column)
    st = store(org)
    with st.lock_for(t["slug"]):
        if len(t["columns"]) >= MAX_COLUMNS:
            raise _err(f"Table {t['name']} already has {MAX_COLUMNS} columns.")
        _no_dupes([*t["columns"], col])
        t["columns"].append(col)
        t["updated_ts"] = time.time()
        st.save(t)
    org.audit(by, "table_column_add", t["id"], {"table": t["name"], "column": describe_column(col)})
    _emit(org, t)
    return col


def edit_column(org, ref, column: str, *, by: str = "human", name=None, type=None, options=None,
                private=None) -> dict:
    """Rename a column, change its type or options, or mark it private. Existing values are converted to the new
    type; if any can't be, nothing changes and the error names one."""
    t = get(org, ref)
    old = get_column(t, column)
    new = parse_column({"name": old["name"] if name is None else name, "type": old["type"] if type is None else type,
                        "options": old["options"] if options is None else options,
                        "private": old["private"] if private is None else private})
    st = store(org)
    with st.lock_for(t["slug"]):
        _no_dupes([c for c in t["columns"] if c is not old] + [new])
        converted, bad = {}, []
        if (new["type"], new["options"]) != (old["type"], old["options"]):
            for r in t["rows"]:
                v = r["values"].get(old["name"])
                if v is None:
                    continue
                try:
                    converted[r["id"]] = coerce(new, text_of(v), org.root)
                except OrgError as e:
                    bad.append((r, e))
            if bad:
                r, e = bad[0]
                raise _err(f"{len(bad)} row(s) can't be converted, e.g. {r['id']} ({row_label(t, r)}): {e} "
                           "Fix or clear those cells first.")
        for r in t["rows"]:
            if old["name"] in r["values"]:
                v = r["values"].pop(old["name"])
                v = converted.get(r["id"], v)
                if v is not None:
                    r["values"][new["name"]] = v
        t["columns"][t["columns"].index(old)] = new
        t["updated_ts"] = time.time()
        st.save(t)
    org.audit(by, "table_column_edit", t["id"], {"table": t["name"], "before": describe_column(old),
                                                 "after": describe_column(new)})
    _emit(org, t)
    return new


def delete_column(org, ref, column: str, by: str = "human") -> None:
    t = get(org, ref)
    col = get_column(t, column)
    st = store(org)
    with st.lock_for(t["slug"]):
        t["columns"].remove(col)
        for r in t["rows"]:
            r["values"].pop(col["name"], None)
        t["updated_ts"] = time.time()
        st.save(t)
    org.audit(by, "table_column_delete", t["id"], {"table": t["name"], "column": describe_column(col)})
    _emit(org, t)


# ------------------------------------------------------------------ rows
def parse_fields(raw) -> dict:
    """Fields as an object, a JSON object in a string, or 'col=value' pairs, one per line or separated by ';'."""
    if isinstance(raw, dict):
        return raw
    s = str(raw or "").strip()
    if not s:
        raise _err("Give the fields to set, e.g. {\"customer\": \"Ann\", \"price\": 120}.")
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        raise _err("fields isn't a JSON object. Write it like {\"customer\": \"Ann\", \"price\": 120}.")
    out = {}
    for part in re.split(r"[;\n]", s):
        if not part.strip():
            continue
        k, sep, v = part.partition("=")
        if not sep:
            raise _err(f"Can't read '{_one(part, 60)}'. Write fields as {{\"column\": value}} or column=value.")
        out[k.strip()] = v.strip()
    return out


def _clean_values(org, t: dict, fields) -> dict:
    fields = parse_fields(fields)
    if not fields:
        raise _err("Give at least one field to set.")
    out = {}
    for k, v in fields.items():
        col = get_column(t, str(k))
        out[col["name"]] = coerce(col, v, org.root)
    return out


def get_row(t: dict, row_id) -> dict:
    rid = str(row_id or "").strip()
    for r in t["rows"]:
        if r["id"] == rid:
            return r
    raise _err(f"No row {_one(rid, 40)} in table {t['name']}.")


def add_row(org, ref, fields, by: str = "human") -> dict:
    t = get(org, ref)
    values = _clean_values(org, t, fields)
    st = store(org)
    with st.lock_for(t["slug"]):
        if len(t["rows"]) >= MAX_ROWS:
            raise _err(f"Table {t['name']} is full ({MAX_ROWS:,} rows). Delete old rows or start another table.")
        now = time.time()
        r = {"id": new_id("rw"), "values": {k: v for k, v in values.items() if v is not None}, "created_ts": now,
             "updated_ts": now, "created_by": by, "updated_by": by}
        t["rows"].append(r)
        t["updated_ts"] = now
        try:
            st.save(t)
        except Exception:
            t["rows"].remove(r)
            raise
    org.audit(by, "table_row_add", t["id"], {"table": t["name"], "row": r["id"], "label": row_label(t, r),
                                             "fields": masked(t, r["values"])})
    _emit(org, t)
    return r


def update_row(org, ref, row_id, fields, by: str = "human") -> dict:
    t = get(org, ref)
    st = store(org)
    with st.lock_for(t["slug"]):
        r = get_row(t, row_id)
        values = _clean_values(org, t, fields)
        before = {k: r["values"].get(k) for k in values}
        for k, v in values.items():
            if v is None:
                r["values"].pop(k, None)
            else:
                r["values"][k] = v
        r["updated_ts"] = t["updated_ts"] = time.time()
        r["updated_by"] = by
        st.save(t)
    changed = {k for k in values if before[k] != values[k]}
    org.audit(by, "table_row_edit", t["id"], {"table": t["name"], "row": r["id"], "label": row_label(t, r),
                                              "before": masked(t, {k: before[k] for k in changed}),
                                              "after": masked(t, {k: values[k] for k in changed})})
    _emit(org, t)
    return r


def delete_row(org, ref, row_id, by: str = "human") -> None:
    t = get(org, ref)
    st = store(org)
    with st.lock_for(t["slug"]):
        r = get_row(t, row_id)
        t["rows"].remove(r)
        t["updated_ts"] = time.time()
        st.save(t)
    org.audit(by, "table_row_delete", t["id"], {"table": t["name"], "row": r["id"], "label": row_label(t, r)})
    _emit(org, t)


# ------------------------------------------------------------------ query
OPS = ("!=", ">=", "<=", "=", ">", "<", "~")
_COND = re.compile(r"^\s*(.+?)\s*(!=|>=|<=|==|=|>|<|~)\s*(.*?)\s*$", re.S)


def parse_where(t: dict, where, reveal: bool = True) -> list[tuple]:
    """'status=open, price>100, due<2026-12-31, name~smith' -> [(column or None for id, op, target)]. Conditions are
    separated by commas, ';' or ' and '; all must hold."""
    if not where:
        return []
    parts = where if isinstance(where, (list, tuple)) else re.split(r"\s*[,;]\s*|\s+and\s+", str(where), flags=re.I)
    out = []
    for p in parts:
        p = str(p).strip()
        if not p:
            continue
        m = _COND.match(p)
        if not m:
            raise _err(f"Can't read the filter '{_one(p, 60)}'. Write it like status=open, price>100, "
                       "due<2026-12-31 or name~smith (contains). Operators: = != > >= < <= ~")
        name, op, raw = m.group(1), m.group(2), m.group(3).strip().strip("'\"")
        op = "=" if op == "==" else op
        if name.strip().lower() == "id":
            out.append((None, op, raw))
            continue
        col = get_column(t, name)
        if col.get("private") and not reveal:
            raise _err(f"Column {col['name']} is private: workers can't filter or sort by it.")
        target = raw
        if raw and op != "~":
            if col["type"] == "number":
                target = _number(raw, col["name"])
            elif col["type"] == "date":
                target = _date(raw, col["name"])
            elif col["type"] == "bool":
                target = _bool(raw, col["name"])
        if col["type"] == "bool" and op not in ("=", "!=", "~"):
            raise _err(f"{col['name']} is yes/no: filter it with = or !=.")
        out.append((col, op, target))
    return out


def _cmp(op: str, a, b) -> bool:
    return {"=": a == b, "!=": a != b, ">": a > b, ">=": a >= b, "<": a < b, "<=": a <= b}[op]


def _matches(row: dict, cond: tuple) -> bool:
    col, op, target = cond
    v = row["id"] if col is None else row["values"].get(col["name"])
    if target == "" and op in ("=", "!="):               # status=  -> the cell is empty
        return (v is None) == (op == "=")
    if v is None:
        return op == "!="
    if op == "~":
        return str(target).lower() in text_of(v).lower()
    if col is not None and col["type"] in ("number", "date", "bool"):
        try:
            return _cmp(op, v, target)
        except TypeError:
            return False
    return _cmp(op, str(v).lower(), str(target).lower())


def _sort_key(col: dict, v):
    if col["type"] in ("text", "choice", "link"):
        return str(v).lower()
    return v


def parse_sort(t: dict, sort, reveal: bool = True) -> list[tuple[dict, bool]]:
    """'price', '-price', 'price desc', 'due, -price' -> [(column, descending)]."""
    out = []
    for part in [p.strip() for p in str(sort or "").split(",") if p.strip()]:
        desc = part.startswith("-")
        part = part.lstrip("-+").strip()
        m = re.fullmatch(r"(.+?)\s+(asc|desc|ascending|descending)", part, re.I)
        if m:
            part, desc = m.group(1), m.group(2).lower().startswith("desc")
        col = get_column(t, part)
        if col.get("private") and not reveal:
            raise _err(f"Column {col['name']} is private: workers can't filter or sort by it.")
        out.append((col, desc))
    return out


def query(org, ref, where=None, sort=None, limit: int | None = QUERY_DEFAULT, reveal: bool = True) -> tuple[dict, list, int]:
    """(table, rows, matched): the rows that match every filter, sorted (empty cells last), at most `limit`."""
    t = get(org, ref)
    conds = parse_where(t, where, reveal)
    keys = parse_sort(t, sort, reveal)
    rows = [r for r in t["rows"] if all(_matches(r, c) for c in conds)]
    for col, desc in reversed(keys):        # stable sorts, last key first
        have = [r for r in rows if r["values"].get(col["name"]) is not None]
        empty = [r for r in rows if r["values"].get(col["name"]) is None]
        have.sort(key=lambda r: _sort_key(col, r["values"][col["name"]]), reverse=desc)
        rows = have + empty
    matched = len(rows)
    if limit is not None:
        rows = rows[:max(1, int(limit))]
    return t, rows, matched


def _cell_out(s: str) -> str:
    s = " ".join(s.split()).replace("|", "/")
    return s[:OUT_CELL] + "…" if len(s) > OUT_CELL else s


def render(t: dict, rows: list, matched: int, reveal: bool, columns=None) -> str:
    """Rows as a compact text table, capped at OUT_CHARS so it fits a small local model's context."""
    cols = t["columns"]
    if columns:
        names = columns if isinstance(columns, (list, tuple)) else [c for c in str(columns).split(",") if c.strip()]
        cols = [get_column(t, n) for n in names]
    hidden = [c["name"] for c in cols if c.get("private") and not reveal]
    head = f"{t['name']}: {matched} of {len(t['rows'])} rows match" + (f", showing {len(rows)}" if len(rows) < matched else "") + "."
    if hidden:
        head += f" Private (hidden from workers): {', '.join(hidden)}."
    if not rows:
        return head
    lines = [head, " | ".join(["id", *[c["name"] for c in cols]])]
    used = sum(len(x) + 1 for x in lines)
    shown = 0
    for r in rows:
        line = " | ".join([r["id"], *[_cell_out(_shown(c, r["values"].get(c["name"]), reveal)) for c in cols]])
        if used + len(line) + 1 > OUT_CHARS:
            break
        lines.append(line)
        used += len(line) + 1
        shown += 1
    if shown < len(rows):
        lines.append(f"(+{len(rows) - shown} rows cut to fit: narrow with where or columns, or lower the limit)")
    return "\n".join(lines)


def list_text(org) -> str:
    ts = all_tables(org)
    if not ts:
        return "No tables yet."
    lines = [f"{len(ts)} table{'s' if len(ts) != 1 else ''}:"]
    used = len(lines[0])
    for t in ts:
        line = (f"- {t['name']} ({len(t['rows'])} rows): " + ", ".join(describe_column(c) for c in t["columns"])
                + (f". {t['description']}" if t["description"] else ""))
        line = line[:600]
        if used + len(line) > OUT_CHARS:
            lines.append(f"(+{len(ts) - len(lines) + 1} more tables)")
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


def row_text(t: dict, r: dict, reveal: bool) -> str:
    bits = [f"{c['name']}={_cell_out(_shown(c, r['values'].get(c['name']), reveal))}"
            for c in t["columns"] if r["values"].get(c["name"]) is not None]
    return ", ".join(bits)[:OUT_CHARS] or "(empty)"


def prompt_line(org) -> str:
    """One short line for a leader's briefing; "" when the business has no tables."""
    ts = all_tables(org)
    if not ts:
        return ""
    names = ", ".join(f"{t['name']} ({len(t['rows'])} rows)" for t in ts[:PROMPT_TABLES])
    more = f", +{len(ts) - PROMPT_TABLES} more" if len(ts) > PROMPT_TABLES else ""
    return f"Tables (records; read with table_query): {names}{more}."


def summary(t: dict) -> dict:
    return {"id": t["id"], "slug": t["slug"], "name": t["name"], "description": t["description"],
            "columns": t["columns"], "rows": len(t["rows"]), "created_ts": t["created_ts"],
            "updated_ts": t["updated_ts"], "by": t["by"]}


# ------------------------------------------------------------------ search
def search_items(org):
    """(table, row, title, body) for company search: private columns are left out of both."""
    for t in all_tables(org):
        public = [c for c in t["columns"] if not c.get("private")]
        for r in t["rows"]:
            body = "\n".join(f"{c['name']}: {text_of(r['values'][c['name']])}" for c in public
                             if r["values"].get(c["name"]) is not None)
            yield t, r, f"{t['name']}: {row_label(t, r)}", body


# ------------------------------------------------------------------ CSV
def _csv_cell(s: str) -> str:
    from .research import _csv_cell as quote
    return quote(s)


def _when(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def export_csv(org, ref, by: str = "human") -> str:
    """The whole table as CSV (private columns included: this is the boss's copy). Text that a spreadsheet would run
    as a formula (= + - @) is quoted with a leading apostrophe, like research.py does."""
    t = get(org, ref)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", *[_csv_cell(c["name"]) for c in t["columns"]], "created", "updated"])
    for r in t["rows"]:
        cells = []
        for c in t["columns"]:
            v = r["values"].get(c["name"])
            cells.append(text_of(v) if c["type"] == "number" or isinstance(v, (int, float)) else _csv_cell(text_of(v)))
        w.writerow([r["id"], *cells, _when(r["created_ts"]), _when(r["updated_ts"])])
    org.audit(by, "table_export", t["id"], {"table": t["name"], "rows": len(t["rows"])})
    return buf.getvalue()


def _unquote(s: str) -> str:
    return s[1:] if s[:1] == "'" and s[1:2] in FORMULA_START else s


def _infer_type(values: list[str]) -> str:
    vals = [v for v in values if v.strip()]
    if not vals:
        return "text"

    def all_ok(fn) -> bool:
        for v in vals:
            try:
                fn(v, "x")
            except OrgError:
                return False
        return True
    if all(not re.fullmatch(r"0\d+", v.strip()) for v in vals) and all_ok(_number):   # 007 stays text (zip codes)
        return "number"
    if all(re.match(r"\d{4}-\d\d-\d\d", v.strip()) for v in vals) and all_ok(_date):
        return "date"
    if all(v.strip().lower() in ("yes", "no", "true", "false") for v in vals):
        return "bool"
    return "text"


def import_preview(org, ref, csv_text: str, by: str = "human") -> dict:
    """Read a CSV for the boss to check: into the table `ref`, or a new table of that name (columns inferred from
    the header and the values). Nothing changes until import_confirm(token)."""
    text = str(csv_text or "")
    if len(text) > MAX_IMPORT_CHARS:
        raise _err(f"That CSV is too big ({len(text):,} characters; at most {MAX_IMPORT_CHARS:,}).")
    text = text.lstrip("\ufeff")
    try:
        lines = list(csv.reader(io.StringIO(text)))
    except csv.Error as e:
        raise _err(f"That isn't a CSV file I can read: {e}")
    lines = [ln for ln in lines if any(c.strip() for c in ln)]
    if not lines:
        raise _err("The CSV is empty. Its first line names the columns.")
    header = [_unquote(_one(h, MAX_COL_NAME + 20)) for h in lines[0]]
    data = lines[1:]
    t = find(org, ref)
    new = t is None
    if new:
        name = _clean_table_name(ref)
        cols, idx = [], []
        for i, h in enumerate(header):
            h = _one(re.sub(r"[=<>!~,;:|()\"]", " ", h), MAX_COL_NAME)
            if not h or h.lower() in RESERVED:
                continue
            col = parse_column({"name": h, "type": _infer_type([_unquote(r[i]) if i < len(r) else "" for r in data])})
            cols.append(col)
            idx.append(i)
        if not cols:
            raise _err("The CSV's first line should name the columns.")
        _no_dupes(cols)
        if len(cols) > MAX_COLUMNS:
            raise _err(f"A table has at most {MAX_COLUMNS} columns; this CSV has {len(cols)}.")
        if count(org) >= MAX_TABLES:
            raise _err(f"This business already has {MAX_TABLES} tables. Delete one first.")
        room = MAX_ROWS
    else:
        name, cols, idx = t["name"], [], []
        for i, h in enumerate(header):
            try:
                col = get_column(t, h)
            except OrgError:
                continue
            if col not in cols:
                cols.append(col)
                idx.append(i)
        if not cols:
            raise _err(f"None of the CSV's columns ({', '.join(header[:10])}) match table {t['name']}'s columns "
                       f"({', '.join(c['name'] for c in t['columns'])}).")
        room = MAX_ROWS - len(t["rows"])
    skipped = [h for h in header if h and h.lower() not in {c["name"].lower() for c in cols}
               and h.lower() not in RESERVED]
    rows, errors = [], []
    for n, line in enumerate(data, start=2):
        values = {}
        try:
            for col, i in zip(cols, idx):
                v = coerce(col, _unquote(line[i]) if i < len(line) else "", org.root)
                if v is not None:
                    values[col["name"]] = v
        except OrgError as e:
            errors.append({"line": n, "error": str(e)})
            continue
        if values:
            rows.append(values)
    problem = ""
    if len(rows) > room:
        problem = (f"Only {room:,} more rows fit in {name} (at most {MAX_ROWS:,}); this CSV has {len(rows):,}. "
                   "Split it, or delete old rows first.")
    elif not rows:
        problem = "No rows to import."
    st = store(org)
    now = time.time()
    for k in [k for k, p in st.pending.items() if now - p["ts"] > IMPORT_TTL_S]:
        st.pending.pop(k, None)
    while len(st.pending) >= MAX_PENDING:
        st.pending.pop(min(st.pending, key=lambda k: st.pending[k]["ts"]))
    token = _secrets.token_hex(8)
    if not problem:
        st.pending[token] = {"slug": None if new else t["slug"], "name": name, "columns": cols, "rows": rows,
                             "ts": now, "by": by}
    return {"token": token if not problem else "", "table": name, "new": new, "columns": cols,
            "skipped_columns": skipped, "count": len(rows), "sample": rows[:10], "errors": errors[:20],
            "error_count": len(errors), "problem": problem, "can_import": not problem}


def import_confirm(org, token: str, by: str = "human") -> dict:
    st = store(org)
    p = st.pending.pop(str(token or ""), None)
    if not p or time.time() - p["ts"] > IMPORT_TTL_S:
        raise _err("That import preview has expired or was already used. Preview the CSV again.")
    if p["slug"] is None:
        t = create(org, p["name"], p["columns"], by=by)
    else:
        t = st.tables.get(p["slug"])
        if not t:
            raise _err(f"Table {p['name']} was deleted after the preview.")
    with st.lock_for(t["slug"]):
        if len(t["rows"]) + len(p["rows"]) > MAX_ROWS:
            raise _err(f"Only {MAX_ROWS - len(t['rows']):,} more rows fit in {t['name']}. Preview the CSV again.")
        now = time.time()
        added = []
        for values in p["rows"]:
            clean = {}
            for k, v in values.items():
                col = next((c for c in t["columns"] if c["name"] == k), None)
                if col is None:
                    continue           # the column was deleted after the preview
                clean[k] = coerce(col, v, org.root)
            added.append({"id": new_id("rw"), "values": {k: v for k, v in clean.items() if v is not None},
                          "created_ts": now, "updated_ts": now, "created_by": by, "updated_by": by})
        t["rows"].extend(added)
        t["updated_ts"] = now
        try:
            st.save(t)
        except Exception:
            del t["rows"][-len(added):]
            raise
    org.audit(by, "table_import", t["id"], {"table": t["name"], "rows": len(added), "new_table": p["slug"] is None})
    _emit(org, t)
    return {"table": summary(t), "added": len(added)}
