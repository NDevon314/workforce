"""Company templates: export a business as a .zip and start a new business from one.

A template holds the shape of a company, not its history: the org chart (names, titles, tiers, specialties, coaching
notes, notebooks, who reports to whom, team and company budgets), its routines, its playbook of lessons, its brain mode and
its business goals (as targets: progress starts again at 0 and every goal is open).
No tasks, inbox, logs, token counts or costs, and never a key: every text goes through `redact`, and workspace files
(optional) skip secret-looking names, big files and Workforce's own `.workforce` folder.

Importing makes a NEW business with its own id and folder. Everyone starts paused, so nothing runs (or spends) until
you press Resume.
"""
from __future__ import annotations

import io
import json
import os
import re
import stat
import time
import zipfile
from email import policy
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

from .budgets import PERIODS
from .config import tier_available
from .models import PAUSED, Agent, Routine, new_id
from .org import WORKER_ONLY, Org
from .secrets import redact, secret_values

FORMAT = "workforce-company-template"
VERSION = 1
MAX_FILE = 20 * 1024 ** 2            # workspace files over this are left out of an export
MAX_UNPACKED = 200 * 1024 ** 2       # an import may unpack to at most this
MAX_ENTRIES = 20000
MAX_AGENTS = 500
IMPORTED_NOTE = "Imported from template; press Resume to start"

# Workspace files never exported: credentials by name, and folders that are tooling, not work.
SECRET_FILE = re.compile(r"(?i)(^|/)(\.env(\..*)?|secrets?\.(env|json|ya?ml|toml)|.*\.(pem|key|p12|pfx|keystore|jks)"
                         r"|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|credentials?(\..*)?|\.npmrc|\.pypirc|\.netrc"
                         r"|\.git-credentials|config\.yaml|.*token.*\.json)$")
SKIP_DIRS = {".workforce", ".git", ".hg", ".svn", "node_modules", ".venv", "venv", ".venv-win", ".venv-linux", "__pycache__", ".ssh", ".aws",
             ".gnupg", ".cache",
             # Agent and editor config that would run commands or steer agents in the new business (hooks, MCP servers)
             ".claude", ".mcp.json", "claude.md", "claude.local.md", "agents.md", ".vscode", ".idea", ".cursor",
             ".github", ".gitattributes", ".gitmodules", ".gitconfig"}
# Answers the boss typed into questions (decisions.py): legal names, emails, addresses. Never in an exported template.
BOSS_ANSWERS = "docs/boss-decisions/"
# Names Windows keeps for devices, with or without an extension ("NUL.txt" is the NUL device too).
RESERVED = {"con", "prn", "aux", "nul", "conin$", "conout$", *(f"com{i}" for i in "0123456789¹²³"),
            *(f"lpt{i}" for i in "0123456789¹²³")}


def _norm_part(part: str) -> str:
    """A path part as Windows sees it: case doesn't matter and trailing dots and spaces are dropped (".GIT." is .git)."""
    return part.lower().rstrip(". ")


def _blocked_part(part: str) -> bool:
    """A part a template must never write or export: tooling folders (at any depth) and Windows device names."""
    n = _norm_part(part)
    return not n or n in SKIP_DIRS or n.split(".", 1)[0].rstrip(" ") in RESERVED


def _is_link(p: Path) -> bool:
    """A symlink or an NTFS junction (either can point outside the workspace)."""
    try:
        return p.is_symlink() or bool(getattr(os.path, "isjunction", lambda _p: False)(p))
    except OSError:
        return True


class TemplateError(Exception):
    pass


# ---------------------------------------------------------------- export
def _clean(v):
    """Redact every string inside a JSON-able value."""
    if isinstance(v, str):
        return redact(v)
    if isinstance(v, list):
        return [_clean(x) for x in v]
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    return v


def _ordered(org) -> list:
    """Staff on the payroll, top-down (parents before their reports), so keys read naturally."""
    alive = {a.id: a for a in org.agents.values() if a.alive}
    out, seen = [], set()
    level = sorted((a for a in alive.values() if a.parent_id not in alive), key=lambda a: a.hired_ts)
    while level:
        nxt = []
        for a in level:
            if a.id in seen:
                continue
            seen.add(a.id)
            out.append(a)
            nxt += sorted((b for b in alive.values() if b.parent_id == a.id), key=lambda b: b.hired_ts)
        level = nxt
    out += [a for a in alive.values() if a.id not in seen]   # a broken parent loop: keep them, at the top level
    return out


def build(org, company_name: str = "") -> dict:
    """The company.json of a template."""
    staff = _ordered(org)
    keys = {a.id: f"a{i + 1}" for i, a in enumerate(staff)}
    key = lambda ref: keys.get(ref) or ("human" if ref in (None, "", "human") else "system")  # noqa: E731
    agents = [{"key": keys[a.id], "name": a.name, "title": a.title, "kind": a.kind, "tier": a.tier,
               "specialty": a.specialty, "role_tag": a.role_tag, "guidance": a.guidance, "notebook": a.notebook,
               "parent": keys.get(a.parent_id), "assists": keys.get(a.helps), "token_budget": a.token_budget, "budget_cost_usd": a.budget_cost_usd,
               "budget_period": a.budget_period} for a in staff]
    routines = [{"title": r.title, "brief": r.brief, "assignee": keys[r.assignee_id], "schedule": r.schedule,
                 "enabled": r.enabled, "created_by": key(r.created_by)}
                for r in org.routines.values() if r.assignee_id in keys]
    playbook = [{"topic": l.get("topic", "general"), "text": l.get("text", ""), "ts": l.get("ts"),
                 "author": key(l.get("author_id")), **({"triggers": list(l["triggers"])} if l.get("triggers") else {})}
                for l in org.lessons]
    goal_list = [{"text": g["text"], "metric": g.get("metric") or "", "target": g.get("target"), "due": g.get("due") or "",
                  "owner": keys.get(g.get("owner_id") or ""), "notes": g.get("notes") or ""}
                 for g in getattr(org, "goals", []) if g.get("status") != "dropped"]
    cb = org.company_budget or {}
    company_budget = ({"tokens": cb.get("tokens"), "cost_usd": cb.get("cost_usd"), "period": cb.get("period") or "total"}
                      if cb.get("tokens") or cb.get("cost_usd") else None)
    data = {"format": FORMAT, "version": VERSION, "exported_at": time.time(),
            "name": company_name or org.company_name or "Business",
            "settings": {"brain_mode": org.brain_mode, "company_budget": company_budget},
            "agents": agents, "routines": routines, "playbook": playbook, "goals": goal_list}
    return _clean(data)


def _secret_bytes() -> list[bytes]:
    return [v.encode() for v in secret_values()]


def _workspace_files(root: Path):
    """(path, relative name) of workspace files worth exporting, and [(relative name, reason)] left out. Never follows
    a symlink or junction, and never reads a file that resolves outside the workspace."""
    keep, skipped = [], []
    base = root.resolve()
    found = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        d = Path(dirpath)
        dirnames[:] = sorted(n for n in dirnames
                             if _norm_part(n) not in SKIP_DIRS and not _is_link(d / n))   # never walk into a link
        found += [d / n for n in filenames if _norm_part(n) not in SKIP_DIRS]
    for p in sorted(found):
        rel = p.relative_to(root).as_posix()
        if _is_link(p) or not p.is_file():
            continue
        try:
            if not p.resolve().is_relative_to(base):
                continue
        except OSError:
            continue
        if rel.lower().startswith(BOSS_ANSWERS):
            skipped.append((rel, "the boss's answers (can hold personal details)"))
            continue
        if SECRET_FILE.search(rel):
            skipped.append((rel, "looks like a secret"))
            continue
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if size > MAX_FILE:
            skipped.append((rel, f"over {MAX_FILE // 1024 ** 2} MB"))
            continue
        keep.append((p, rel))
    return keep, skipped


def _file_bytes(p: Path, secrets: list[bytes]) -> bytes | None:
    """The file as it goes in the zip: text through `redact`; binaries as they are unless they hold a real key
    (then None: left out)."""
    raw = p.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None if any(s in raw for s in secrets) else raw
    clean = redact(text)
    return raw if clean == text else clean.encode("utf-8")


def write_zip(org, dest: Path, include_files: bool = False, company_name: str = "") -> dict:
    """Write the template to `dest`. Returns the company.json that went in."""
    data = build(org, company_name)
    skipped = []
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
        if include_files:
            files, skipped = _workspace_files(Path(org.root))
            secrets = _secret_bytes()
            total = 0
            for p, rel in files:
                try:
                    body = _file_bytes(p, secrets)
                except OSError:
                    skipped.append((rel, "couldn't be read"))
                    continue
                if body is None:
                    skipped.append((rel, "holds a key"))
                    continue
                if total + len(body) > MAX_UNPACKED - 10 * 1024 ** 2:   # leave room so the zip imports again
                    skipped.append((rel, "the template is full (200 MB)"))
                    continue
                total += len(body)
                z.writestr("files/" + rel, body)
            data["files_included"] = True
            data["skipped_files"] = [{"path": r, "reason": why} for r, why in skipped]
        z.writestr("company.json", redact(json.dumps(data, indent=2, default=str)))
    return data


# ---------------------------------------------------------------- import
def read_upload(body: bytes, content_type: str) -> tuple[bytes, dict]:
    """The zip and any form fields from an upload: multipart/form-data (field `file`, plus e.g. `name`), or the raw
    zip as the request body."""
    if not content_type.lower().startswith("multipart/"):
        return body, {}
    msg = BytesParser(policy=policy.HTTP).parsebytes(b"Content-Type: " + content_type.encode("latin-1") + b"\r\n\r\n" + body)
    if not msg.is_multipart():
        raise TemplateError("Couldn't read the upload. Send the template .zip as the form field 'file'.")
    zipdata, fields = None, {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True) or b""
        if part.get_filename() or name == "file":
            if zipdata is None:
                zipdata = payload
        elif name:
            fields[name] = payload.decode("utf-8", "replace")
    if zipdata is None:
        raise TemplateError("No template file in the upload. Send the .zip as the form field 'file'.")
    return zipdata, fields


def _safe_name(name: str) -> str | None:
    """The entry's path inside the zip, or None if it could land outside the folder it's unpacked into."""
    if not name or "\x00" in name:
        return None
    n = name.replace("\\", "/")
    if n.startswith("/") or re.match(r"^[A-Za-z]:", n) or n.startswith("//"):
        return None
    parts = PurePosixPath(n).parts
    if any(p in ("..",) or ":" in p for p in parts):
        return None
    return "/".join(p for p in parts if p not in ("", "."))


def open_zip(data: bytes) -> tuple[dict, list[tuple[str, bytes]]]:
    """Check a template zip and read it: (company.json, [(workspace path, bytes)]). Raises TemplateError on anything
    unsafe: a path that climbs out of the folder (../, absolute, drive letters), links, too many entries, or more than
    200 MB unpacked."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise TemplateError("That isn't a zip file. Pick a template exported from Workforce (.zip).")
    with z:
        infos = z.infolist()
        if len(infos) > MAX_ENTRIES:
            raise TemplateError(f"The template has more than {MAX_ENTRIES} files.")
        if sum(i.file_size for i in infos) > MAX_UNPACKED:
            raise TemplateError(f"The template unpacks to more than {MAX_UNPACKED // 1024 ** 2} MB.")
        for i in infos:
            if _safe_name(i.filename) is None:
                raise TemplateError(f"Unsafe path in the template: '{i.filename}'. Nothing was imported.")
            if stat.S_ISLNK(i.external_attr >> 16):
                raise TemplateError(f"The template contains a link ('{i.filename}'). Nothing was imported.")
        names = {_safe_name(i.filename): i for i in infos}
        if "company.json" not in names:
            raise TemplateError("No company.json in the zip: this isn't a Workforce company template.")
        total, files = 0, []

        def read(i) -> bytes:
            nonlocal total
            out = bytearray()
            with z.open(i) as fh:
                while chunk := fh.read(1024 * 1024):
                    total += len(chunk)
                    if total > MAX_UNPACKED:   # sizes in the zip's directory can lie
                        raise TemplateError(f"The template unpacks to more than {MAX_UNPACKED // 1024 ** 2} MB.")
                    out += chunk
            return bytes(out)

        try:
            company = json.loads(read(names["company.json"]).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise TemplateError("company.json in the template isn't valid JSON.")
        if not isinstance(company, dict) or company.get("format") != FORMAT:
            raise TemplateError("This zip isn't a Workforce company template (company.json has the wrong format).")
        for n, i in names.items():
            if i.is_dir() or not n.startswith("files/"):
                continue
            rel = n[len("files/"):]
            if not rel or any(_blocked_part(x) for x in rel.split("/")):
                continue   # never let a template write Workforce's own state, a .git folder or a device name
            files.append((rel, read(i)))
    return company, files


def _s(v, n: int) -> str:
    return redact(str(v or ""))[:n]


def plan(company: dict, cfg: dict) -> dict:
    """Turn a template's company.json into ready-to-save state for a new business (fresh ids, everyone paused)."""
    h = cfg["hiring"]
    raw = [a for a in (company.get("agents") or []) if isinstance(a, dict)][:MAX_AGENTS]
    ids = {}
    for a in raw:
        k = str(a.get("key") or "")
        if k and k not in ids:
            ids[k] = new_id("ag")
    kinds = {str(a.get("key")): ("leader" if a.get("kind") == "leader" else "worker") for a in raw}
    agents, names = [], set()
    for a in raw:
        k = str(a.get("key") or "")
        if ids.get(k) is None or any(x.id == ids[k] for x in agents):
            continue
        kind = kinds[k]
        tier = str(a.get("tier") or "")
        tc = cfg["tiers"].get(tier)
        if (not tc or not tier_available(cfg, tier)
                or (kind == "leader" and tc.get("real_provider", tc["provider"]) in WORKER_ONLY)):
            # This computer doesn't have that tier: use the usual one for the job.
            tier = (h["leader_tiers"][0] if a.get("parent") else h["top_tier"]) if kind == "leader" else h["worker_tiers"][0]
            tc = cfg["tiers"][tier]
        parent = a.get("parent")
        parent_id = ids.get(str(parent)) if parent and kinds.get(str(parent)) == "leader" else None
        name = _s(a.get("name"), 24) or "Agent"
        base, n = name, 2
        while name in names:
            name, n = f"{base[:20]} {n}", n + 1
        names.add(name)
        try:
            budget = int(a["token_budget"]) if a.get("token_budget") else None
        except (TypeError, ValueError):
            budget = None
        cost = _money(a.get("budget_cost_usd"))
        period = str(a.get("budget_period") or "total")
        agents.append(Agent(id=ids[k], name=name, kind=kind, title=_s(a.get("title"), 60) or "Staff", tier=tier,
                            provider=tc["provider"], model=str(tc.get("model", "")),
                            specialty=_s(a.get("specialty"), 4000), role_tag=_s(a.get("role_tag"), 20),
                            guidance=_s(a.get("guidance"), 2500), notebook=_s(a.get("notebook"), 20000),
                            parent_id=parent_id, status=PAUSED, activity=IMPORTED_NOTE, hired_by="human",
                            token_budget=budget if budget and budget > 0 else None, budget_cost_usd=cost,
                            budget_period=period if period in PERIODS else "total"))
    # Assistants: only of a worker under the same leader, who isn't an assistant too.
    wants = {ids[k]: ids.get(str(a.get("assists") or "")) for a in raw if ids.get(k := str(a.get("key") or ""))}
    made = {a.id: a for a in agents}
    for a in agents:
        mate = made.get(wants.get(a.id))
        if (mate and mate is not a and a.kind == mate.kind == "worker" and mate.parent_id == a.parent_id
                and not wants.get(mate.id)):
            a.helps = mate.id
    # A parent loop (a reports to b reports to a) can't be drawn: cut it at the top level.
    by_id = {a.id: a for a in agents}
    for a in agents:
        seen, cur = {a.id}, a
        while cur.parent_id:
            if cur.parent_id in seen or cur.parent_id not in by_id:
                cur.parent_id = None
                break
            seen.add(cur.parent_id)
            cur = by_id[cur.parent_id]

    from .routines import next_run, normalize
    from .org import OrgError
    who = lambda ref: ids.get(str(ref)) or "human"   # noqa: E731
    now, routines = time.time(), []
    for r in company.get("routines") or []:
        if not isinstance(r, dict) or str(r.get("assignee")) not in ids:
            continue
        title, brief = _s(r.get("title"), 120).strip(), redact(str(r.get("brief") or "")).strip()
        try:
            sched = normalize(str(r.get("schedule") or ""))
        except OrgError:
            continue
        if not title or not brief:
            continue
        rt = Routine(new_id("rt"), title, brief, ids[str(r["assignee"])], sched, created_by=who(r.get("created_by")),
                     enabled=bool(r.get("enabled", True)))
        rt.next_ts = next_run(sched, now)
        routines.append(rt)

    lessons = []
    for l in (company.get("playbook") or [])[-500:]:
        if not isinstance(l, dict) or not str(l.get("text") or "").strip():
            continue
        try:
            ts = float(l.get("ts") or now)
        except (TypeError, ValueError):
            ts = now
        lesson = {"id": new_id("ls"), "ts": ts, "author_id": who(l.get("author")),
                  "topic": _s(l.get("topic"), 60).strip() or "general", "text": _s(l.get("text"), 600).strip()}
        if words := Org.clean_triggers(l.get("triggers") if isinstance(l.get("triggers"), (list, str)) else None):
            lesson["triggers"] = [redact(w) for w in words]
        lessons.append(lesson)

    from . import goals as goal_mod
    goal_list = []
    raw_goals = company.get("goals") if isinstance(company.get("goals"), list) else []
    for g in raw_goals[:goal_mod.MAX_GOALS]:
        if not isinstance(g, dict) or not str(g.get("text") or "").strip():
            continue
        clean = goal_mod.normalize({"text": _s(g.get("text"), goal_mod.MAX_TEXT), "metric": _s(g.get("metric"), goal_mod.MAX_METRIC),
                                    "target": g.get("target"), "due": g.get("due"), "notes": _s(g.get("notes"), goal_mod.MAX_NOTES),
                                    "owner_id": ids.get(str(g.get("owner"))) or "", "by": "human"})
        clean.update(id=new_id("gl"), current=0, status="open", updated_ts=now, created_ts=now)   # targets, not results
        goal_list.append(clean)

    raw_settings = company.get("settings") if isinstance(company.get("settings"), dict) else {}
    mode = str(raw_settings.get("brain_mode") or "")
    settings = {"brain_mode": mode, "local_reason": "Imported from template" if mode == "local" else ""} \
        if mode in ("auto", "local", "cloud") else {}
    company_budget = {}
    cb = raw_settings.get("company_budget")
    if isinstance(cb, dict):
        try:
            tokens = int(cb["tokens"]) if cb.get("tokens") else None
        except (TypeError, ValueError):
            tokens = None
        cost, period = _money(cb.get("cost_usd")), str(cb.get("period") or "total")
        if (tokens and tokens > 0) or cost:
            company_budget = {"tokens": tokens if tokens and tokens > 0 else None, "cost_usd": cost,
                              "period": period if period in PERIODS else "total"}
    return {"agents": agents, "routines": routines, "lessons": lessons, "settings": settings,
            "company_budget": company_budget, "goals": goal_list}


def _money(v) -> float | None:
    try:
        f = round(float(v), 2) if v else None
    except (TypeError, ValueError):
        return None
    return f if f and f > 0 and f == f and f != float("inf") else None


def write_state(folder: Path, p: dict, files: list[tuple[str, bytes]]) -> None:
    """Fill a new business's empty folder: workspace files, then the saved state its Org loads on start."""
    root = folder.resolve()
    for rel, body in files:
        if any(_blocked_part(x) for x in rel.split("/")):   # checked in open_zip too
            continue
        dest = (root / rel).resolve()
        if root not in dest.parents:   # checked in open_zip too; never write outside the folder
            raise TemplateError(f"Unsafe path in the template: '{rel}'.")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body)
    meta = root / ".workforce"
    meta.mkdir(parents=True, exist_ok=True)
    state = {"version": 1, "agents": [{**a.to_dict(), "log": []} for a in p["agents"]], "tasks": [], "questions": [],
             "directives": [], "feed": [], "lessons": p["lessons"], "routines": [r.to_dict() for r in p["routines"]],
             "settings": p["settings"], "company_budget": p.get("company_budget") or {}, "goals": p.get("goals") or []}
    (meta / "state.json").write_text(redact(json.dumps(state, default=str)), encoding="utf-8")


def after_start(org, source: str) -> None:
    """The new business is running: say how to start it, and write its playbook file."""
    for f in [f for f in org.feed if f.text == "Company restored from saved state."]:
        org.feed.remove(f)   # true of how it loaded, but this is a new business: the import line says what happened
    for a in org.agents.values():
        if a.alive and a.status == PAUSED:
            org.log(a, "system", IMPORTED_NOTE + ".")
    org._write_playbook()
    org.audit("human", "import_template", "company", {"from": source, "agents": len(org.agents),
                                                      "routines": len(org.routines), "lessons": len(org.lessons),
                                                      "goals": len(getattr(org, "goals", []))})
    org._feed("system", f"{IMPORTED_NOTE}. ({len([a for a in org.agents.values() if a.alive])} staff, "
                        f"{len(org.routines)} routine(s), {len(org.lessons)} lesson(s) from \"{source}\".)",
              from_id="system")
    org._dirty = True
