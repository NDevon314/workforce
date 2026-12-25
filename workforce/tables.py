"""Records tables: a structured place for business records (orders, leads, a colouring book's page manifest), so
agents stop keeping ad-hoc markdown lists.

A table is one JSON file, `.workforce/tables/<slug>.json` (kept out of state.json, which is rewritten often):

    {id, slug, name, description, columns, rows, created_ts, updated_ts, by}

- a column is {name, type, options, private}. Types: text, number, date (YYYY-MM-DD), bool, choice (one of `options`)
  and link (a workspace file path, checked like every agent path: inside the workspace, never .workforce).
- a row is {id, values, created_ts, updated_ts, created_by, updated_by}; `values` holds only the cells that are set.

Every write goes to a temporary file, then `os.replace`, under a per-table lock; a change whose save fails is undone
in memory (SaveError, a 503 from the API). Caps: MAX_TABLES tables, MAX_ROWS rows per table, MAX_CELL characters per
cell. Numbers are stored without losing digits: an int, an exact float, or else the digits as text.

Privacy: a column marked `private` (a customer's email) is masked as "(private)" in the tool output a worker gets;
leaders see it. Its values are kept outside the workspace, in ~/.workforce/private/<business>/<table slug>.json (the
table file holds "(private)" in their place), and never go into the feed, the audit log, the agents' activity logs,
dashboard events or company search. The boss sees everything in the Tables view and the CSV export. This stops casual
exposure, not a determined agent: anything with a shell can read whatever the Windows user can.

Agents: table_list, table_query, table_add_row and table_update_row for leaders and workers (offered only once the
business has a table, to keep small local prompts small), table_create for leaders. The boss does everything else
(columns, deleting, CSV import and export) in the dashboard.
"""
from __future__ import annotations

import contextlib
import csv
import datetime as _dt
import decimal
import hashlib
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
BAD_NAME_CHARS = set('=<>!~,;:|()"/')   # filter syntax, the column spec syntax, and / (it splits a URL path)
TRUE = {"true", "yes", "y", "1", "x", "on", "t", "done", "checked", "✓", "✔"}
FALSE = {"false", "no", "n", "0", "off", "f", "unchecked", "-"}
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _err(msg: str) -> OrgError:
    return OrgError(msg)


def _one(s, n: int) -> str:
    return " ".join(str(s or "").split())[:n]


# ------------------------------------------------------------------ the store (one per business)
class SaveError(OrgError):
    """A table couldn't be written to disk (the change was undone). The API answers 503."""


def private_root() -> Path:
    """Where private column values live: outside every workspace, so a worker reading files (Claude Code's Read, a
    shell command) doesn't find them next to the table."""
    return Path.home() / ".workforce" / "private"


def private_dir(org) -> Path:
    cid = str(getattr(org, "company_id", "") or "")
    if cid:
        key = _slugify(cid)
    else:   # a single business started without a company id: name it after its workspace (stable and unique)
        root = str(Path(org.root).resolve()).lower()
        key = f"{_slugify(Path(org.root).name)}-{hashlib.sha1(root.encode()).hexdigest()[:8]}"
    return private_root() / key


def _write_atomic(path: Path, text: str, what: str) -> None:
    """The whole file to a temporary file, then os.replace over the old one (a crash never leaves half a file)."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(5):     # Windows: a virus scanner or indexer can hold the file for a moment
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise SaveError(f"Couldn't save {what}: the file is busy. Try again.")
                time.sleep(0.05)
    except SaveError:
        raise
    except OSError as e:
        raise SaveError(f"Couldn't save {what}: {e.strerror or e}. Check the disk, then try again.")


class Store:
    """The tables of one business, loaded from disk once and kept in memory. Changes are saved file by file.

    Private values: {row id: {column id: value}} in their own file outside the workspace (keyed by the column's id,
    so renaming a column can't orphan them). Saving writes three times so a crash or a failed write never loses one:
    the private file as the union of what's on disk and the new values, then the table file, then the private file
    pruned to the new values. If the table file can't be written, the private file is put back as it was.

    Locks, always taken in this order: `lock` (creating or deleting a table), then a table's own lock (any change to
    it, and its save). `_guard` only protects the dict of table locks and is never held while taking another."""

    def __init__(self, meta: Path, private: Path | None = None):
        self.dir = Path(meta) / DIR
        self.private = Path(private) if private else None   # None: private values stay in memory only (tests)
        self.tables: dict[str, dict] = {}            # slug -> table
        self.on_disk: dict[str, dict] = {}           # slug -> the private file's content as last read or written
        self.lock = threading.RLock()
        self._guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}
        self.pending: dict[str, dict] = {}           # CSV import previews waiting for the boss's Confirm
        self.load()

    def _private_file(self, slug: str) -> Path | None:
        return self.private / f"{slug}.json" if self.private else None

    @staticmethod
    def _read_json(path: Path | None) -> dict:
        if not path or not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {str(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}

    def load(self) -> None:
        self.tables, self.on_disk = {}, {}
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
            if not t or t["slug"] in self.tables:
                continue
            secret = self._read_json(self._private_file(t["slug"]))
            self.on_disk[t["slug"]] = secret
            migrate = any(isinstance(c, dict) and not c.get("id") for c in raw.get("columns") or [])   # give ids
            hidden = [c for c in t["columns"] if c.get("private")]
            for r in t["rows"]:
                vals = secret.get(r["id"]) or {}
                for c in hidden:
                    cell = r["values"].pop(c["name"], None)
                    if cell is None:   # the table file decides which private cells exist: a cleared cell stays cleared,
                        if vals.get(c["id"]) is not None or vals.get(c["name"]) is not None:
                            migrate = True     # even if a crash skipped pruning the private file (then prune it now)
                        continue
                    v = vals.get(c["id"])
                    if v is None and vals.get(c["name"]) is not None:     # saved by name (an older build)
                        v, migrate = vals[c["name"]], True
                    if v is None and cell is not None and cell != MASK:   # a real value left in the table file
                        v, migrate = cell, True
                    if v is not None:
                        r["values"][c["name"]] = v
            self.tables[t["slug"]] = t
            if migrate and self.private:
                try:
                    self.save(t)            # once, so the plain value leaves the workspace
                except SaveError:
                    pass
        self._scrub_deleted()

    def _scrub_deleted(self) -> None:
        """Deleted tables (tables/deleted/) keep their files for undoing by hand; private values found in them move to
        the private store's deleted/ folder, under the same file name."""
        trash = self.dir / "deleted"
        if not self.private or not trash.is_dir():
            return
        for p in trash.glob("*.json"):
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
            cols = [c for c in raw.get("columns") or [] if isinstance(c, dict) and c.get("private")]
            moved: dict = {}
            for r in raw.get("rows") or []:
                vals = r.get("values") if isinstance(r, dict) else None
                if not isinstance(vals, dict):
                    continue
                for c in cols:
                    v = vals.get(c.get("name"))
                    if v is not None and v != MASK:
                        moved.setdefault(str(r.get("id")), {})[str(c.get("id") or c.get("name"))] = v
                        vals[c.get("name")] = MASK
            if not moved:
                continue
            dest = self.private / "deleted" / p.name
            old = self._read_json(dest)
            try:
                _write_atomic(dest, json.dumps({k: {**old.get(k, {}), **v} for k, v in {**old, **moved}.items()},
                                               ensure_ascii=False, default=str), "a deleted table")
                _write_atomic(p, json.dumps(raw, ensure_ascii=False, default=str), "a deleted table")
            except SaveError:
                pass

    def lock_for(self, slug: str) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(slug, threading.RLock())

    def save(self, t: dict) -> None:
        hidden = {c["name"]: c["id"] for c in t["columns"] if c.get("private")}
        secret, rows = {}, []
        for r in t["rows"]:
            vals = r["values"]
            mine = {hidden[k]: v for k, v in vals.items() if k in hidden}
            if mine:
                secret[r["id"]] = mine
            rows.append({**r, "values": {k: (MASK if k in hidden else v) for k, v in vals.items()}})
        what = f"table {t['name']}"
        with self.lock_for(t["slug"]):
            pf = self._private_file(t["slug"])
            old = self.on_disk.get(t["slug"], {})
            if pf:
                union = {rid: {**old.get(rid, {}), **secret.get(rid, {})} for rid in {*old, *secret}}
                if union != old:                                         # 1. old and new values together
                    _write_atomic(pf, json.dumps(union, ensure_ascii=False, default=str), what)
                    self.on_disk[t["slug"]] = union
            try:                                                         # 2. the table, private cells masked
                _write_atomic(self.dir / f"{t['slug']}.json",
                              json.dumps({**t, "rows": rows}, ensure_ascii=False, default=str), what)
            except SaveError:
                if pf and self.on_disk.get(t["slug"]) != old:            # put the private file back as it was
                    try:
                        _write_atomic(pf, json.dumps(old, ensure_ascii=False, default=str), what)
                        self.on_disk[t["slug"]] = old
                    except SaveError:
                        pass                                             # the union stays: nothing is lost
                raise
            if pf and self.on_disk.get(t["slug"], {}) != secret:         # 3. only the values still in the table
                try:
                    _write_atomic(pf, json.dumps(secret, ensure_ascii=False, default=str), what)
                    self.on_disk[t["slug"]] = secret
                except SaveError:
                    pass                                                 # the union stays: a superset, nothing lost

    def remove_file(self, t: dict) -> None:
        """A deleted table's files move to a deleted/ folder (not loaded), so a mistake can be undone by hand."""
        stamp = int(time.time())
        for path in (self.dir / f"{t['slug']}.json", self._private_file(t["slug"])):
            if not path or not path.exists():
                continue
            trash = path.parent / "deleted"
            try:
                trash.mkdir(parents=True, exist_ok=True)
                os.replace(path, trash / f"{t['slug']}-{stamp}.json")
            except OSError:
                path.unlink(missing_ok=True)
        self.on_disk.pop(t["slug"], None)


def store(org) -> Store:
    st = getattr(org, "_tables", None)
    if st is None or st.dir != Path(org.meta) / DIR:
        st = Store(org.meta, private_dir(org))
        org._tables = st
    return st


def count(org) -> int:
    return len(store(org).tables)


def all_tables(org) -> list[dict]:
    return sorted(store(org).tables.values(), key=lambda t: t["created_ts"])


def _emit(org, t: dict | None, slug: str = "") -> None:
    """Tell the dashboard a table changed. Names and counts only: never a cell (no private value reaches the event log)."""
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


def safe_name(name) -> str:
    """A column name with the characters names can't have turned into spaces (CSV headers, old saves)."""
    return _one(re.sub("[" + re.escape("".join(sorted(BAD_NAME_CHARS))) + "]", " ", str(name or "")), MAX_COL_NAME)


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
    cid = str(c.get("id") or "")
    col = {"id": cid if re.fullmatch(r"cl_[0-9a-z]{1,32}", cid) else new_id("cl"),   # stable across renames
           "name": _clean_col_name(c.get("name")), "type": _clean_type(c.get("type")), "options": [],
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
    seen: set[str] = set()
    for c in cols:              # ids sent twice (a copied column) get a new one
        if c["id"] in seen:
            c["id"] = new_id("cl")
        seen.add(c["id"])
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
_THOUSANDS = re.compile(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?")
SAFE_INT = 2 ** 53           # bigger whole numbers are kept as their digits (a browser would round them)


def _not_number(v, col: str, why: str = "") -> OrgError:
    return _err(f"{col} is a number column: '{_one(v, 60)}' isn't a number.{why}")


MAX_EXPONENT = 50            # |powers of ten| a number may have: 1e1000000 would take seconds to turn into digits


def _too_big(v, col: str) -> OrgError:
    return _err(f"{col}: '{_one(v, 40)}' isn't a number we can store (at most {MAX_EXPONENT} digits either side "
                "of the point, and not NaN or infinity).")


def _number(v, col: str):
    """A number, stored without losing digits: an int, a float that holds the value exactly, or else the digits as
    text ("12345678901234567890", "0.12345678901234567891"). Commas only as thousands separators (1,234.5). Anything
    that goes wrong is an OrgError, never a crash or a long stall."""
    try:
        return _number_of(v, col)
    except OrgError:
        raise
    except (ValueError, OverflowError, ArithmeticError):
        raise _too_big(v, col)


def _number_of(v, col: str):
    if isinstance(v, bool):
        raise _err(f"{col} is a number column, not yes/no.")
    if isinstance(v, int):
        if v.bit_length() > 3.33 * MAX_EXPONENT:
            raise _too_big("a very long number", col)
        return v if abs(v) < SAFE_INT else str(v)
    if isinstance(v, float):
        if not math.isfinite(v) or (v and abs(math.log10(abs(v))) > MAX_EXPONENT):
            raise _too_big(v, col)
        return int(v) if v.is_integer() and abs(v) < SAFE_INT else v
    s = str(v).strip().replace(" ", "").replace("\u00a0", "")
    s = s[1:] if s[:1] in ("$", "£", "€") else s
    s = s[:-1] if s.endswith("%") else s
    if "," in s:
        if not _THOUSANDS.fullmatch(s):
            raise _not_number(v, col, " Use a dot for decimals (1.5); commas only between groups of three digits "
                                      "(1,234.5).")
        s = s.replace(",", "")
    if "_" in s:
        raise _not_number(v, col)
    try:
        d = decimal.Decimal(s)
    except decimal.InvalidOperation:
        raise _not_number(v, col)
    if not d.is_finite() or (d and abs(d.adjusted()) > MAX_EXPONENT):   # before any int(): 1e1000000 would hang
        raise _too_big(v, col)
    if d == d.to_integral_value():
        i = int(d)
        return i if abs(i) < SAFE_INT else str(i)
    f = float(d)
    return f if decimal.Decimal(repr(f)) == d else s.lstrip("+")


def _dec(v) -> decimal.Decimal:
    """A stored number (int, float or digits kept as text) for comparing and sorting."""
    return decimal.Decimal(repr(v) if isinstance(v, float) else str(v))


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


_EXPECTED = {"text": f"text of at most {MAX_CELL:,} characters", "number": "a number, with a dot for decimals",
             "date": "a date, YYYY-MM-DD", "bool": "yes or no", "link": "a file path inside the workspace"}


def coerce(col: dict, v, root=None):
    """A cell value checked against its column's type. None (or empty text) clears the cell. The error for a private
    column never repeats the value (it reaches agents, logs and the dashboard)."""
    if not col.get("private"):
        return _coerce(col, v, root)
    try:
        return _coerce(col, v, root)
    except OrgError:
        want = f"one of: {', '.join(col['options'])}" if col["type"] == "choice" else _EXPECTED.get(col["type"], "")
        raise _err(f"Invalid value for {col['name']} (a private column, so the value isn't shown). "
                   f"Expected {want}.")


def _coerce(col: dict, v, root=None):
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
            p = safe_path(Path(root), s.replace("\\", "/"))     # "\" is no separator on Linux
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
        return repr(v)          # the shortest text that reads back as exactly this number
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
    cols, renamed = [], {}
    for c in raw.get("columns") or []:
        try:
            col = parse_column(c)
        except OrgError:
            if not isinstance(c, dict):
                continue
            try:     # a name saved before one of its characters was forbidden: keep the column, renamed
                col = parse_column({**c, "name": safe_name(c.get("name"))})
            except OrgError:
                continue
            renamed[str(c.get("name"))] = col["name"]
        if col["name"].lower() not in {x["name"].lower() for x in cols}:
            cols.append(col)
    names = {c["name"] for c in cols}
    rows = []
    for r in raw.get("rows") or []:
        if not isinstance(r, dict) or not isinstance(r.get("values"), dict):
            continue
        vals = {renamed.get(k, k): v for k, v in r["values"].items()}
        rows.append({"id": str(r.get("id") or new_id("rw")),
                     "values": {k: v for k, v in vals.items() if k in names and v is not None},
                     "created_ts": float(r.get("created_ts") or now), "updated_ts": float(r.get("updated_ts") or now),
                     "created_by": str(r.get("created_by") or "human"), "updated_by": str(r.get("updated_by") or "human")})
    return {"id": str(raw.get("id") or new_id("tb")), "slug": _slugify(str(raw.get("slug") or slug or name)),
            "name": name, "description": _one(raw.get("description"), MAX_DESC), "columns": cols[:MAX_COLUMNS],
            "rows": rows[:MAX_ROWS], "created_ts": float(raw.get("created_ts") or now),
            "updated_ts": float(raw.get("updated_ts") or now), "by": str(raw.get("by") or "human")}


# ------------------------------------------------------------------ tables
def find(org, ref) -> dict | None:
    """A table by name (exact first, then ignoring case), then by id or slug."""
    raw = _one(ref, MAX_NAME + 10)
    key = raw.lower()
    if not key:
        return None
    ts = list(store(org).tables.values())
    for test in (lambda t: t["name"] == raw, lambda t: t["name"].lower() == key,
                 lambda t: t["id"].lower() == key, lambda t: t["slug"] == key, lambda t: t["slug"] == _slugify(key)):
        hit = next((t for t in ts if test(t)), None)
        if hit:
            return hit
    return None


def get(org, ref) -> dict:
    t = find(org, ref)
    if not t:
        names = ", ".join(t["name"] for t in all_tables(org)[:20]) or "none yet"
        raise _err(f"No table '{_one(ref, 60)}'. Tables: {names}.")
    return t


def _named(org, name: str, other_than: dict | None = None) -> dict | None:
    """The table with this name, ignoring case (names are unique that way)."""
    return next((t for t in store(org).tables.values()
                 if t is not other_than and t["name"].lower() == name.lower()), None)


def _snapshot(t: dict) -> dict:
    return {"meta": {k: t[k] for k in ("name", "description", "updated_ts")},
            "columns": [{**c, "options": list(c["options"])} for c in t["columns"]], "rows": list(t["rows"]),
            "vals": [(r, dict(r["values"]), r["updated_ts"], r["updated_by"]) for r in t["rows"]]}


def _restore(t: dict, snap: dict) -> None:
    t.update(snap["meta"])
    t["columns"][:] = snap["columns"]
    t["rows"][:] = snap["rows"]
    for r, vals, ts, by in snap["vals"]:
        r["values"], r["updated_ts"], r["updated_by"] = vals, ts, by


@contextlib.contextmanager
def _change(org, t: dict):
    """Change a table under its lock, then save it. If anything fails (a bad value, a full disk) the table is put back
    as it was, so memory and disk never disagree."""
    st = store(org)
    with st.lock_for(t["slug"]):
        snap = _snapshot(t)
        try:
            yield
            t["updated_ts"] = time.time()
            st.save(t)
        except BaseException:
            _restore(t, snap)
            raise


def create(org, name: str, columns, by: str = "human", description: str = "") -> dict:
    name = _clean_table_name(name)
    cols = parse_columns(columns)
    st = store(org)
    with st.lock:
        if _named(org, name):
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
        st.save(t)                     # first: a table that couldn't be saved isn't added
        st.tables[slug] = t
    org.audit(by, "table_create", t["id"], {"name": name, "columns": [describe_column(c) for c in cols]})
    if by not in ("human", "system"):
        org._feed("system", f"{org.name_of(by)} made a table: {name} ({', '.join(c['name'] for c in cols)})",
                  from_id=by)
    _emit(org, t)
    return t


def update(org, ref, *, by: str = "human", name=None, description=None) -> dict:
    t = get(org, ref)
    before = {"name": t["name"], "description": t["description"]}
    with _change(org, t):
        if name is not None:
            name = _clean_table_name(name)
            if _named(org, name, other_than=t):
                raise _err(f"There is already a table called '{name}'.")
            t["name"] = name
        if description is not None:
            t["description"] = redact(_one(description, MAX_DESC))
    after = {"name": t["name"], "description": t["description"]}
    org.audit(by, "table_edit", t["id"], {"before": {k: v for k, v in before.items() if after[k] != v},
                                          "after": {k: v for k, v in after.items() if before[k] != v}})
    _emit(org, t)
    return t


def delete(org, ref, by: str = "human") -> None:
    t = get(org, ref)
    st = store(org)
    org.audit(by, "table_delete", t["id"], {"name": t["name"], "rows": len(t["rows"])})   # first: names the table
    with st.lock, st.lock_for(t["slug"]):          # the same order as everywhere: the store, then the table
        st.remove_file(t)
        st.tables.pop(t["slug"], None)
    _emit(org, None, t["slug"])


def add_column(org, ref, column, by: str = "human") -> dict:
    t = get(org, ref)
    col = parse_column(column)
    with _change(org, t):
        if len(t["columns"]) >= MAX_COLUMNS:
            raise _err(f"Table {t['name']} already has {MAX_COLUMNS} columns.")
        _no_dupes([*t["columns"], col])
        t["columns"].append(col)
    org.audit(by, "table_column_add", t["id"], {"table": t["name"], "column": describe_column(col)})
    _emit(org, t)
    return col


def edit_column(org, ref, column: str, *, by: str = "human", name=None, type=None, options=None,
                private=None) -> dict:
    """Rename a column, change its type or options, or mark it private. Existing values are converted to the new
    type; if any can't be, nothing changes and the error names one."""
    t = get(org, ref)
    old = get_column(t, column)
    new = parse_column({"id": old["id"], "name": old["name"] if name is None else name,
                        "type": old["type"] if type is None else type,
                        "options": old["options"] if options is None else options,
                        "private": old["private"] if private is None else private})
    with _change(org, t):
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
                vals = dict(r["values"])
                v = converted.get(r["id"], vals.pop(old["name"]))
                vals.pop(old["name"], None)
                if v is not None:
                    vals[new["name"]] = v
                r["values"] = vals
        t["columns"][t["columns"].index(old)] = new
    org.audit(by, "table_column_edit", t["id"], {"table": t["name"], "before": describe_column(old),
                                                 "after": describe_column(new)})
    _emit(org, t)
    return new


def delete_column(org, ref, column: str, by: str = "human") -> None:
    t = get(org, ref)
    col = get_column(t, column)
    with _change(org, t):
        t["columns"].remove(col)
        for r in t["rows"]:
            if col["name"] in r["values"]:
                r["values"] = {k: v for k, v in r["values"].items() if k != col["name"]}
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
    with _change(org, t):
        if len(t["rows"]) >= MAX_ROWS:
            raise _err(f"Table {t['name']} is full ({MAX_ROWS:,} rows). Delete old rows or start another table.")
        now = time.time()
        r = {"id": new_id("rw"), "values": {k: v for k, v in values.items() if v is not None}, "created_ts": now,
             "updated_ts": now, "created_by": by, "updated_by": by}
        t["rows"].append(r)
    org.audit(by, "table_row_add", t["id"], {"table": t["name"], "row": r["id"], "label": row_label(t, r),
                                             "fields": masked(t, r["values"])})
    _emit(org, t)
    return r


def update_row(org, ref, row_id, fields, by: str = "human") -> dict:
    t = get(org, ref)
    with _change(org, t):
        r = get_row(t, row_id)
        values = _clean_values(org, t, fields)
        before = {k: r["values"].get(k) for k in values}
        vals = dict(r["values"])
        for k, v in values.items():
            if v is None:
                vals.pop(k, None)
            else:
                vals[k] = v
        r["values"] = vals
        r["updated_ts"] = time.time()
        r["updated_by"] = by
    changed = {k for k in values if before[k] != values[k]}
    org.audit(by, "table_row_edit", t["id"], {"table": t["name"], "row": r["id"], "label": row_label(t, r),
                                              "before": masked(t, {k: before[k] for k in changed}),
                                              "after": masked(t, {k: values[k] for k in changed})})
    _emit(org, t)
    return r


def delete_row(org, ref, row_id, by: str = "human") -> None:
    t = get(org, ref)
    with _change(org, t):
        r = get_row(t, row_id)
        t["rows"].remove(r)
    org.audit(by, "table_row_delete", t["id"], {"table": t["name"], "row": r["id"], "label": row_label(t, r)})
    _emit(org, t)


# ------------------------------------------------------------------ query
OPS = ("!=", ">=", "<=", "=", ">", "<", "~")
_COND = re.compile(r"^\s*(.+?)\s*(!=|>=|<=|==|=|>|<|~)\s*(.*?)\s*$", re.S)


def split_where(s: str) -> list[str]:
    """Conditions separated by ',', ';' or ' and ', except inside a quoted value (customer="Smith, Jones") and a
    thousands comma in a number (price>1,000)."""
    parts, cur, quote, i = [], [], "", 0
    while i < len(s):
        ch = s[i]
        if quote:
            cur.append(ch)
            quote = "" if ch == quote else quote
            i += 1
            continue
        before = "".join(cur).rstrip()
        if ch in "\"'" and before[-1:] in ("=", "<", ">", "~"):    # a value that starts with a quote
            quote = ch
        elif ch in ",;" and not (ch == "," and before[-1:].isdigit() and before == "".join(cur)
                                 and re.match(r"\d{3}(?!\d)", s[i + 1:])):
            parts.append("".join(cur))
            cur, i = [], i + 1
            continue
        else:
            m = re.match(r"\s+and\s+", s[i:], re.I)
            if m and before:
                parts.append("".join(cur))
                cur, i = [], i + m.end()
                continue
        cur.append(ch)
        i += 1
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


def _unquote_value(v: str) -> str:
    v = v.strip()
    return v[1:-1] if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'" else v


def parse_where(t: dict, where, reveal: bool = True) -> list[tuple]:
    """'status=open, price>100, due<2026-12-31, name~smith' -> [(column or None for id, op, target)]. Conditions are
    separated by commas, ';' or ' and '; all must hold. Quote a value that has a comma: customer="Smith, Jones"."""
    if not where:
        return []
    parts = where if isinstance(where, (list, tuple)) else split_where(str(where))
    out = []
    for p in parts:
        p = str(p).strip()
        if not p:
            continue
        m = _COND.match(p)
        if not m:
            raise _err(f"Can't read the filter '{_one(p, 60)}'. Write it like status=open, price>100, "
                       "due<2026-12-31 or name~smith (contains). Operators: = != > >= < <= ~. Filters are "
                       "separated by commas or ' and ': quote a value that has either, e.g. "
                       "customer=\"Smith and Jones\".")
        name, op, raw = m.group(1), m.group(2), _unquote_value(m.group(3))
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
    if col is not None and col["type"] == "number":
        try:
            return _cmp(op, _dec(v), _dec(target))
        except (TypeError, decimal.InvalidOperation):
            return False
    if col is not None and col["type"] in ("date", "bool"):
        try:
            return _cmp(op, v, target)
        except TypeError:
            return False
    return _cmp(op, str(v).lower(), str(target).lower())


def _sort_key(col: dict, v):
    if col["type"] in ("text", "choice", "link"):
        return str(v).lower()
    if col["type"] == "number":
        try:
            return _dec(v)
        except decimal.InvalidOperation:
            return decimal.Decimal(0)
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


def log_args(org, name: str, args: dict) -> dict:
    """A table tool's arguments as they go into the agent's activity log (shown live, saved in state.json, quoted in
    handoff notes): the values of private columns are replaced by (private)."""
    if name not in ("table_add_row", "table_update_row") or not isinstance(args, dict):
        return args
    try:
        fields = parse_fields(args.get("fields"))
    except OrgError:
        return {**args, "fields": "(not shown)"}
    t = find(org, args.get("table"))
    out = {}
    for k, v in fields.items():      # fail closed: a field is shown only when its column is known and not private
        col = next((c for c in t["columns"] if c["name"].lower() == _one(k, MAX_COL_NAME + 10).lower()), None) \
            if t else None
        out[k] = v if (col and not col.get("private")) or v in (None, "") else MASK
    return {**args, "fields": out}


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


def _plain_number(v: str) -> bool:
    """Text that reads back the same as a number: no leading + or 0 (a phone number, a zip code like 007) and at most
    15 digits (an order or card number). Anything else stays text when a CSV's types are guessed."""
    s = v.strip()
    if s[:1] == "+" or re.match(r"-?0\d", s):
        return False
    return len(re.sub(r"\D", "", s.split("e")[0].split("E")[0])) <= 15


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
    if all(_plain_number(v) for v in vals) and all_ok(_number):
        return "number"
    if all(re.match(r"\d{4}-\d\d-\d\d", v.strip()) for v in vals) and all_ok(_date):
        return "date"
    if all(v.strip().lower() in ("yes", "no", "true", "false") for v in vals):
        return "bool"
    return "text"


def _column_as(name: str, typ: str, values: list[str]) -> dict:
    """A new table's column with the type the boss picked in the preview. A choice takes its options from the
    values."""
    typ = _clean_type(typ)
    opts = []
    if typ == "choice":
        for v in values:
            v = _one(v, MAX_OPTION + 1)
            if v and v.lower() not in {o.lower() for o in opts}:
                opts.append(v)
        if not opts:
            raise _err(f"Column {name} has no values to make choices from. Pick another type.")
        if len(opts) > MAX_OPTIONS:
            raise _err(f"Column {name} has {len(opts)} different values; a choice column has at most {MAX_OPTIONS}. "
                       "Pick text instead.")
    return parse_column({"name": name, "type": typ, "options": opts})


def import_preview(org, ref, csv_text: str, by: str = "human", types: dict | None = None) -> dict:
    """Read a CSV for the boss to check: into the table `ref`, or a new table of that name (column types guessed
    from the values; `types` {column: type} overrides the guesses). Nothing changes until import_confirm(token)."""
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
    types = {str(k).lower(): v for k, v in (types or {}).items() if v}
    t = find(org, ref)
    new = t is None
    guessed = {}
    if new:
        name = _clean_table_name(ref)
        cols, idx = [], []
        for i, h in enumerate(header):
            h = safe_name(h)
            if not h or h.lower() in RESERVED:
                continue
            values = [_unquote(r[i]) if i < len(r) else "" for r in data]
            guessed[h] = _infer_type(values)
            cols.append(_column_as(h, types.get(h.lower()) or guessed[h], values))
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
            "guessed": guessed, "types": TYPES, "skipped_columns": skipped, "count": len(rows), "sample": rows[:10],
            "errors": errors[:20], "error_count": len(errors), "problem": problem, "can_import": not problem}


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
    added: list[dict] = []
    with _change(org, t):
        if len(t["rows"]) + len(p["rows"]) > MAX_ROWS:
            raise _err(f"Only {MAX_ROWS - len(t['rows']):,} more rows fit in {t['name']}. Preview the CSV again.")
        now = time.time()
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
    org.audit(by, "table_import", t["id"], {"table": t["name"], "rows": len(added), "new_table": p["slug"] is None})
    _emit(org, t)
    return {"table": summary(t), "added": len(added)}
