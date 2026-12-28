"""New model versions: what staff run on, what's out now, and a recommendation for each role.

Once a day Workforce reads public version lists: the Claude models page, the GPT models your ChatGPT plan offers (the
list Codex keeps on this computer) and the latest release of each agent program you have. Nothing about you or your
businesses is sent. `updates: {check: false}` in config.yaml turns it off.

For local models it reads Ollama's public library and offers only what fits this computer's graphics card, with room for
the conversation. Which installed one is recommended comes from Workforce's own test (installer.RECOMMENDED_MODELS), not
from how new it is.

It never switches by itself. A new version of a model a role uses is a notice; Switch (after a one-word test of the new
model), Go back and Not now are the owner's. A switch is saved in model_versions.yaml next to the config and lasts until
config.yaml names another model for that role."""
from __future__ import annotations

import asyncio
import copy
import html
import json
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

import httpx
import yaml
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import net
from . import errorlog, installer, local_models, model_picker
from .config import GPT, PAID, ROOT, real_provider, tier_available

FILE = "model_versions.yaml"
CLAUDE_PAGE = "https://platform.claude.com/docs/en/models/overview.md"
NPM = "https://registry.npmjs.org/{}/latest"
HERMES = "https://api.github.com/repos/NousResearch/hermes-agent/releases/latest"
PROGRAMS = {   # key -> (name, where its latest version is listed, the command that updates it)
    "claude_code": ("Claude Code", NPM.format("@anthropic-ai/claude-code"), "claude update"),
    "codex": ("Codex", NPM.format("@openai/codex"), "codex update"),
    "openclaw": ("OpenClaw", NPM.format("openclaw"), "openclaw update"),
    "hermes": ("Hermes", HERMES, "hermes update"),
    "ollama": ("Ollama", "https://api.github.com/repos/ollama/ollama/releases/latest",
               "winget upgrade Ollama.Ollama" if os.name == "nt" else "see ollama.com/download"),
}
OLLAMA = "https://ollama.com"
OLLAMA_LISTS = (OLLAMA + "/search?c=tools&o=newest", OLLAMA + "/search?c=tools")     # staff need tool use
OLLAMA_NAME = re.compile(r"[a-z0-9][a-z0-9.\-]{0,60}")
SPECIAL = re.compile(r"med|audio|omni|embed|guard|ocr|-vl|translate")     # built for one narrow job
ROOM = 2.5 * local_models.GIB        # next to the download: the conversation (16K) and working memory
LOOKUPS, OFFERED, FRESH_DAYS = 16, 5, 240
FIRST_S, EVERY_S, RETRY_S = 45.0, 86400.0, 3600.0
TEST_S = 90.0
MAX_BYTES = 2_000_000
CLAUDE_ID = re.compile(r"claude-([a-z]+)-(\d{1,2}(?:-\d{1,2})?)")
GPT_ID = re.compile(r"gpt-(\d{1,2}(?:\.\d{1,2})?)-([a-z]+)")


class Refused(Exception):
    """A switch that can't be made, with the reason in plain words."""


# --------------------------------------------------------------------------- names and versions
def split(model: str) -> tuple[str, tuple[int, ...]] | None:
    """'claude-opus-5-6' -> ('claude opus', (5, 6)); None for a name without a version, like 'sonnet'."""
    m = str(model or "")
    if c := CLAUDE_ID.fullmatch(m):
        return "claude " + c[1], tuple(int(x) for x in c[2].split("-"))
    if g := GPT_ID.fullmatch(m):
        return "gpt " + g[2], tuple(int(x) for x in g[1].split("."))
    return None


def newer(a: str, b: str) -> bool:
    """a is a later version of the same line of models as b."""
    x, y = split(a), split(b)
    return bool(x and y and x[0] == y[0] and x[1] > y[1])


def _numbers(text: str) -> tuple[int, ...]:
    m = re.search(r"\d+(?:\.\d+)+", str(text or ""))
    return tuple(int(x) for x in m[0].split(".")) if m else ()


# --------------------------------------------------------------------------- what's out now
def read_claude_page(text: str) -> dict:
    """{id: {"price": (in, out)}} of the current Claude models, or {} when the page doesn't look as expected."""
    row = next((ln for ln in text.splitlines() if re.match(r"\|\s*Claude API ID\s*\|", ln)), "")
    ids = [m for m in re.findall(r"`([^`]+)`", row) if CLAUDE_ID.fullmatch(m)]
    return {m: {"price": prices(text).get(m)} for m in ids} if len(ids) >= 2 else {}


def prices(text: str) -> dict:
    out = {}
    for ln in text.splitlines():
        m = re.match(r"\|\s*\[?Claude ([A-Z][a-z]+) (\d+(?:\.\d+)?)\b", ln)
        cost = re.findall(r"\$(\d+(?:\.\d+)?) / MTok", ln)
        if m and len(cost) == 2:
            out.setdefault(f"claude-{m[1].lower()}-{m[2].replace('.', '-')}", (float(cost[0]), float(cost[1])))
    return out


def read_gpt_list(data) -> dict:
    """{id: {"what", "hidden", "moves_to"}} from the list of models Codex keeps for the signed-in ChatGPT plan."""
    out = {}
    for m in data.get("models") or [] if isinstance(data, dict) else []:
        if isinstance(m, dict) and isinstance(m.get("slug"), str) and GPT_ID.fullmatch(m["slug"]):
            up = m.get("upgrade")
            to = up.get("model") if isinstance(up, dict) else None
            out[m["slug"]] = {"what": str(m.get("description") or "")[:200], "hidden": m.get("visibility") != "list",
                              "moves_to": to if isinstance(to, str) and GPT_ID.fullmatch(to) else ""}
    return out


def fits(gb: float, card: int | None) -> bool:
    """A download of `gb` GB runs wholly on the card, with room for the conversation."""
    return bool(card) and gb * 1e9 + ROOM <= 0.95 * card


def read_ollama_list(page: str) -> list[dict]:
    """[{"name", "what", "updated", "pulls"}] from one page of Ollama's library. Cloud-only models are left out."""
    out = []
    for item in page.split("<li ")[1:]:
        name = re.search(r'href="/library/([^"/]+)"', item)
        when = re.search(r'title="Updated ([A-Z][a-z]+ \d{1,2}, \d{4})"', item)
        pulls = re.search(r'title="([\d,]+) downloads"', item)
        what = re.search(r"<p [^>]*>(.*?)</p>", item, re.S)
        if not (name and when and pulls and OLLAMA_NAME.fullmatch(name[1])) or SPECIAL.search(name[1]):
            continue
        try:
            updated = datetime.strptime(when[1], "%B %d, %Y").timestamp()
        except (ValueError, OSError):
            continue
        text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", what[1] if what else ""))).strip()
        out.append({"name": name[1], "what": text[:220], "updated": updated, "pulls": int(pulls[1].replace(",", ""))})
    return out


def read_ollama_sizes(page: str, name: str) -> dict[str, float]:
    """{tag: download in GB} from a model's page of tags."""
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))
    out: dict[str, float] = {}
    for tag, size, unit in re.findall(re.escape(name) + r":([\w.\-]+)[^:]{0,60}?(\d+(?:\.\d+)?) ?([GM]B)\b", text):
        out.setdefault(tag, float(size) / (1 if unit == "GB" else 1000))
    return out


def best_size(sizes: dict[str, float], card: int | None) -> tuple[str, float] | None:
    """The largest ordinary size ("12b", "e4b") that fits the card. None when only toys do."""
    plain = [(gb, tag) for tag, gb in sizes.items() if re.fullmatch(r"e?\d+(?:\.\d+)?b", tag) and fits(gb, card)]
    gb, tag = max(plain, default=(0, ""))
    return (tag, gb) if gb >= min(3.0, 0.2 * (card or 0) / 1e9) and tag else None


async def _look_local(client: httpx.AsyncClient, cfg: dict, seen: dict) -> None:
    if not (cfg.get("ollama") or {}).get("enabled", True):
        return
    card = seen["card"] = await asyncio.to_thread(local_models.card_memory)
    pages = await asyncio.gather(*(_get(client, u) for u in OLLAMA_LISTS), return_exceptions=True)
    found = {m["name"]: m for p in pages if isinstance(p, str) for m in read_ollama_list(p)
             if time.time() - m["updated"] < FRESH_DAYS * 86400}
    mine = {local_models.tier_model(tc, k) for tc in cfg["tiers"].values() if real_provider(tc) == "ollama"
            for k in ("wanted_model", "model")} - {""}
    names = list(dict.fromkeys([*(m.split(":")[0] for m in sorted(mine) if OLLAMA_NAME.fullmatch(m.split(":")[0])),
                                *(m["name"] for m in sorted(found.values(), key=lambda m: -m["pulls"]))]))[:LOOKUPS]
    gate = asyncio.Semaphore(4)

    async def sizes(name: str) -> tuple[str, dict]:
        async with gate:
            return name, read_ollama_sizes(await _get(client, f"{OLLAMA}/library/{name}/tags"), name)
    got = await asyncio.gather(*(sizes(n) for n in names), return_exceptions=True)
    size_of = dict(x for x in got if isinstance(x, tuple))
    seen["sizes"] = {m: size_of[n][t] for m in mine for n, _, t in [m.partition(":")] if t in size_of.get(n, {})}
    offer = [{**found[n], "model": f"{n}:{b[0]}", "gb": b[1]} for n in names if n in found
             for b in [best_size(size_of.get(n, {}), card)] if b]
    seen["local"] = offer[:OFFERED]


def _codex_list() -> dict:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        return read_gpt_list(json.loads((home / "models_cache.json").read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def _version(path: str) -> str:
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20, encoding="utf-8",
                           errors="replace", stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return ".".join(map(str, _numbers(r.stdout or r.stderr)))


async def _get(client: httpx.AsyncClient, url: str) -> str:
    r = await client.get(url)
    r.raise_for_status()
    if len(r.content) > MAX_BYTES:
        raise ValueError("too large")
    return r.text


async def look(cfg: dict) -> dict:
    """One look at every list. A list that can't be read is left out: nothing is claimed about it."""
    seen = {"at": time.time(), "claude": {}, "prices": {}, "gpt": await asyncio.to_thread(_codex_list), "programs": {},
            "card": None, "sizes": {}, "local": []}
    async with net.client(timeout=20, follow_redirects=True, headers={"User-Agent": "workforce-app"}) as client:
        async def claude() -> None:
            page = await _get(client, CLAUDE_PAGE)
            seen["claude"], seen["prices"] = read_claude_page(page), prices(page)

        async def program(key: str, path: str) -> None:
            _, url, _ = PROGRAMS[key]
            have = await asyncio.to_thread(_version, path)
            seen["programs"][key] = {"have": have, "latest": ""}
            d = json.loads(await _get(client, url))
            seen["programs"][key]["latest"] = ".".join(map(str, _numbers(d.get("version") or d.get("tag_name"))))
        await asyncio.gather(claude(), _look_local(client, cfg, seen), *(program(k, p) for k, p in _installed(cfg).items()), return_exceptions=True)
    return seen


def _installed(cfg: dict) -> dict[str, str]:
    from .discover import find_ollama
    from .providers import claude_login, codex_login
    found = cfg.get("detected_agents", {})
    paths = {"claude_code": claude_login.claude_path(cfg), "codex": codex_login.codex_path(cfg),
             "openclaw": found.get("openclaw"), "hermes": found.get("hermes"), "ollama": find_ollama()["bin"]}
    return {k: str(p) for k, p in paths.items() if p and not str(p).startswith("(")}


# --------------------------------------------------------------------------- the owner's choices
def choices_path(cfg: dict) -> Path:
    p = cfg.get("config_path")
    return (Path(p).parent if p else ROOT) / FILE


def load_choices(cfg: dict, path: Path) -> None:
    """Put the saved switches on the configured roles. One made before config.yaml named another model is dropped."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        data = None
    data = data if isinstance(data, dict) else {}
    roles = data.get("roles") if isinstance(data.get("roles"), dict) else {}
    kept = {}
    for tier, c in roles.items():
        tc = cfg["tiers"].get(tier)
        if (isinstance(c, dict) and tc and _name_ok(tc, c.get("model")) and _name_ok(tc, c.get("before"))
                and c.get("config") == tc.get("model")):
            tc["model"] = c["model"]
            kept[tier] = {k: c[k] for k in ("model", "before", "config")}
    skip = data.get("not_now") if isinstance(data.get("not_now"), list) else []
    cfg["model_choices"] = {"roles": kept, "not_now": [str(x) for x in skip]}


def _name_ok(tc: dict, model) -> bool:
    if real_provider(tc) == "ollama":
        return isinstance(model, str) and bool(installer.MODEL_NAME.match(model))
    return bool(split(model))


def _configured(tc: dict) -> str:
    """The role's own model, even while a downloaded one stands in for it (discover.adapt)."""
    return str(tc.get("wanted_model") or tc.get("model") or "")


def _choices(cfg: dict) -> dict:
    return cfg.setdefault("model_choices", {"roles": {}, "not_now": []})


def _save(cfg: dict, new: dict) -> None:
    """Save the choices first, then use them: when the file can't be written, nothing has changed."""
    if cfg.get("mock_mode"):            # the demo saves nothing
        cfg["model_choices"] = new
        return
    p = choices_path(cfg)
    tmp = p.with_suffix(".tmp")
    try:
        _write(p, tmp, new)
    except OSError as e:
        raise Refused(f"Couldn't save the choice, so nothing changed: {e.strerror or type(e).__name__}.") from None
    cfg["model_choices"] = new


def _write(p: Path, tmp: Path, new: dict) -> None:
    tmp.write_text("# Saved by Workforce: model versions you switched roles to, and ones you said not now to. A role "
                   "whose model\n# you change in config.yaml afterwards follows config.yaml.\n"
                   + yaml.safe_dump(new, sort_keys=False), encoding="utf-8")
    os.replace(tmp, p)


# --------------------------------------------------------------------------- the comparison
def _target(model: str, kind: str, seen: dict) -> str:
    """The version to use instead of `model`: the newest of the same line that's offered, or where a retiring one moves."""
    listed = [m for m, x in (seen.get("gpt") or {}).items() if not x["hidden"]] if kind in GPT else list(seen.get("claude") or {})
    best = model
    for m in listed:
        if newer(m, best):
            best = m
    if best == model and kind in GPT:
        to = (seen["gpt"].get(model) or {}).get("moves_to")
        best = to if to and to in seen["gpt"] else model
    return best


def _why(model: str, to: str, kind: str, seen: dict) -> str:
    if kind in GPT:
        if (seen["gpt"].get(model) or {}).get("moves_to") == to:
            return "The one in use is being retired."
        return "Newer version of the same model, on your ChatGPT plan."
    a, b = (seen.get("prices") or {}).get(model), (seen.get("prices") or {}).get(to)
    if a and b:
        if a == b:
            return "Newer version at the same price, so it should use your limit about as fast."
        return ("Newer version that costs less." if b < a else "Newer version, but it costs more, so your limit goes faster.")
    return "Newer version of the same model."


def _local(cfg: dict, orgs: list, tc: dict, seen: dict) -> dict:
    """What a role on a local model should use: installed here, fits the card and did well in Workforce's own test."""
    hosts = [h for h in orgs[0].compute.hosts if h.kind == "ollama"] if orgs else []
    here = all(local_models.is_local_url(h.url) for h in hosts)      # another machine's card isn't known
    card = seen.get("card") if here else None
    have = {local_models.full(m) for h in hosts for m in local_models.usable(cfg.get("ollama") or {}, h.models)}
    want, now = local_models.full(_configured(tc)), local_models.full(str(tc.get("model") or ""))
    size = (seen.get("sizes") or {}).get(want)
    known = {m["model"]: m for m in installer.RECOMMENDED_MODELS}
    good = next((m for m in installer.RECOMMENDED_MODELS if m["model"] in have and (not card or fits(m["gb"], card))), None)
    gb = lambda n: f"{n:.0f} GB"                                                                # noqa: E731
    if card and size and not fits(size, card):
        why = f"{want} needs about {gb((size * 1e9 + ROOM) / local_models.GIB)} of graphics memory and your card has {gb(card / local_models.GIB)}."
    elif have and want not in have:
        why = f"{want} isn't downloaded, so {now} stands in for it."
    elif want in installer.WEAK_MODELS:
        why = installer.WEAK_MODELS[want]
    elif want in known:
        return {"state": "current", "why": known[want]["good_for"] + "."}
    else:
        return {"state": "unchecked", "why": "Your own choice. Workforce hasn't tested this one."}
    if not good or good["model"] == want:
        return {"state": "unchecked", "why": why + " Download one that fits on the Settings page."}
    return {"state": "new", "to": good["model"], "to_name": good["model"], "why": f"{why} {good['good_for']}."}


def rows(cfg: dict, orgs: list, seen: dict) -> list[dict]:
    """One line for each role with a model of its own: who uses it, what it runs on and what's recommended."""
    staff = [a for o in orgs for a in o.agents.values() if a.alive]
    out = []
    for tier, tc in cfg["tiers"].items():
        kind, model = real_provider(tc), str(tc.get("model") or "")
        users = [a for a in staff if model_picker.route(cfg, a) == tier]
        own = [a for a in users if a.model_choice.rpartition(":")[2]]
        if not users and not tier_available(cfg, tier):
            continue
        r = {"role": tier, "name": tc.get("label") or tier, "staff": len(users) - len(own), "own_choice": len(own),
             "now": model_picker.label({**tc, "model": model}), "model": model, "to": "", "to_name": "", "why": "",
             "state": "unchecked", "back": "", "back_to": "", "tested": kind == "anthropic", "local": kind == "ollama", "not_now": False}
        saved = _choices(cfg)["roles"].get(tier)
        if saved and saved["model"] == model:
            r["back"], r["back_to"] = model_picker.label({**tc, "model": saved["before"]}), saved["before"]
        known = seen.get("gpt") if kind in GPT else seen.get("claude") if kind in PAID else None
        if kind == "ollama":
            r.update(_local(cfg, orgs, tc, seen))
            r["not_now"] = f"{tier}:{r['to']}" in _choices(cfg)["not_now"]
        elif kind not in PAID | GPT:
            r["why"] = "Runs its own model on this computer. Change it on the Settings page."
        elif not split(model):
            r["state"], r["why"] = "follows", "Follows the newest version its program knows."
        elif known:
            to = _target(model, kind, seen)
            r["state"] = "new" if to != model else "current"
            if to != model:
                r.update(to=to, to_name=model_picker.label({**tc, "model": to}), why=_why(model, to, kind, seen),
                         not_now=f"{tier}:{to}" in _choices(cfg)["not_now"])
        else:
            r["why"] = "Couldn't read the list of versions."
        out.append(r)
    return out


def programs(seen: dict) -> list[dict]:
    out = []
    for key, v in (seen.get("programs") or {}).items():
        name, _, how = PROGRAMS[key]
        have, latest = _numbers(v["have"]), _numbers(v["latest"])
        out.append({"name": name, "have": v["have"], "latest": v["latest"], "how": how,
                    "new": bool(have and latest and latest > have)})
    return sorted(out, key=lambda p: (not p["new"], p["name"]))


def notice(row: dict) -> str:
    n = row["staff"]
    if row["local"]:
        return (f"{row['name']} would do better on {row['to_name']}, which you already have. {row['why']} "
                "Open this to switch. Nothing changes until you do.")
    return (f"{row['to_name']} is out. Recommended for {row['name']} ({n} {'person' if n == 1 else 'people'}, now on "
            f"{row['now']}). {row['why']} Open this to switch. Nothing changes until you do.")


# --------------------------------------------------------------------------- changing a role's model
async def _try(org, tc: dict, model: str) -> None:
    """One tiny question to the new model, so a version this plan can't use never reaches the staff."""
    from .evals import OneShot
    from .providers import make_provider
    prov = make_provider({**tc, "model": model}, org.cfg, OneShot(org, "Model check"))
    try:
        await asyncio.wait_for(prov.chat("Answer with the single word OK.", [{"role": "user", "content": "Are you there?"}], []), TEST_S)
    except asyncio.TimeoutError:
        raise Refused("The new model didn't answer in time. Nothing changed.") from None
    except Exception as e:  # noqa: BLE001 - whatever the reason, the staff keep the model that works
        raise Refused(f"The new model didn't work here, so nothing changed. The reason given: {str(e)[:300]}") from None


def _set(orgs: list, cfg: dict, tier: str, model: str) -> None:
    before = cfg["tiers"][tier]["model"]
    for c in {id(o.cfg): o.cfg for o in orgs}.values():
        c["tiers"][tier]["model"] = model
        c["tiers"][tier].pop("wanted_model", None)
    cfg["tiers"][tier]["model"] = model
    for o in orgs:
        for rt in o.runtimes.values():
            rt._providers.pop(tier, None)       # a step under way finishes on the old one
        for a in o.agents.values():
            if a.alive and model_picker.route(cfg, a) == tier:
                o.emit_agent(a)
        o.audit("human", "model", None, {"role": tier, "before": before, "after": model})


class Updates:
    """The daily look, what it found and the buttons."""

    def __init__(self, companies):
        self.companies, self.seen, self.task, self.lock = companies, {}, None, asyncio.Lock()

    @property
    def cfg(self) -> dict:
        return self.companies.cfg

    def orgs(self) -> list:
        return list(self.companies.orgs.values())

    def view(self) -> dict:
        seen = self.seen or {"claude": {m: {} for m in model_picker.CLAUDE}, "gpt": {}}
        hosts = [h for o in self.orgs()[:1] for h in o.compute.hosts if h.kind == "ollama"]
        if not all(local_models.is_local_url(h.url) for h in hosts):     # another machine's card isn't known
            seen = {**seen, "card": None, "local": []}
        return {"checked": self.seen.get("at"), "roles": rows(self.cfg, self.orgs(), seen), "programs": programs(seen),
                "local": [{**m, "have": any(m["model"] in h.models for h in hosts)}
                          for m in seen.get("local") or []],
                "card_gb": round(seen["card"] / local_models.GIB) if seen.get("card") else None}

    async def check(self) -> dict:
        async with self.lock:
            if not self.cfg.get("mock_mode"):
                new = await look(self.cfg)      # a list that couldn't be read this time: the last one still counts
                self.seen = {k: v or self.seen.get(k, v) for k, v in new.items()}
                model_picker.learn(self.seen["claude"])
        self.tell()
        return self.view()

    def tell(self) -> None:
        """One notice for each new version of a model somebody uses, once."""
        from .notifications import History
        history, cid = History(self.companies), self.companies.default_id
        for r in self.view()["roles"]:
            if r["state"] == "new" and r["staff"] and not r["not_now"]:
                text = notice(r)
                if history.add(cid, "models", r["role"], text, f"models/{r['role']}/{r['to']}"):
                    for o in self.orgs():
                        o.bus.emit("models", {"text": text})

    def _row(self, role: str) -> dict:
        r = next((r for r in self.view()["roles"] if r["role"] == role), None)
        if not r:
            raise Refused("That role isn't there any more. Close this and open it again.")
        return r

    async def switch(self, org, role: str, model: str) -> dict:
        async with self.lock:
            r = self._row(role)
            if r["state"] != "new" or r["to"] != model:
                raise Refused("The recommendation changed meanwhile. Close this and open it again.")
            tc = self.cfg["tiers"][role]
            old = _configured(tc)
            if real_provider(tc) == "anthropic" and not self.cfg.get("mock_mode"):
                await _try(org, tc, model)
            c = copy.deepcopy(_choices(self.cfg))
            c["roles"][role] = {"model": model, "before": old, "config": (c["roles"].get(role) or {}).get("config", old)}
            _save(self.cfg, c)
            _set(self.orgs(), self.cfg, role, model)
        return self.view()

    async def back(self, role: str, model: str) -> dict:
        """`model`: the version the page offered to go back to. A page left open can't undo a later choice."""
        async with self.lock:
            c = copy.deepcopy(_choices(self.cfg))
            saved = c["roles"].get(role)
            if not saved or not self._row(role)["back"] or saved["before"] != model:
                raise Refused("This changed meanwhile. Close this and open it again.")
            if saved["before"] == saved["config"]:
                del c["roles"][role]
            else:
                c["roles"][role] = {**saved, "model": saved["before"], "before": saved["config"]}
            skip = f"{role}:{saved['model']}"           # just turned down: no notice about it again
            c["not_now"] = [*(x for x in c["not_now"] if x != skip), skip][-100:]
            _save(self.cfg, c)
            _set(self.orgs(), self.cfg, role, saved["before"])
        return self.view()

    async def not_now(self, role: str, model: str) -> dict:
        async with self.lock:
            r, c = self._row(role), copy.deepcopy(_choices(self.cfg))
            if r["to"] != model:
                raise Refused("This changed meanwhile. Close this and open it again.")
            if r["to"] and not r["not_now"]:
                c["not_now"] = [*c["not_now"], f"{role}:{r['to']}"][-100:]
                _save(self.cfg, c)
        return self.view()

    def start(self) -> None:
        if self.cfg.get("mock_mode") or not (self.cfg.get("updates") or {}).get("check", True):
            return

        async def daily() -> None:
            await asyncio.sleep(FIRST_S)        # after the start-up work
            while True:
                try:
                    await self.check()
                except Exception as e:  # noqa: BLE001 - a missed look is never worth an error
                    errorlog.note("looking for new models", e)
                await asyncio.sleep(EVERY_S if self.seen.get("claude") else RETRY_S)
        self.task = asyncio.get_running_loop().create_task(daily())

    def stop(self) -> None:
        if self.task:
            self.task.cancel()


class RoleIn(BaseModel):
    role: str
    model: str = ""


def updates_router(updates: Updates, get_org, same_site) -> APIRouter:
    r = APIRouter(prefix="/api/model-updates")

    async def run(job):
        try:
            return await job
        except Refused as e:
            raise HTTPException(400, str(e)) from None

    @r.get("")
    async def view():
        return updates.view()

    @r.post("/check", dependencies=[Depends(same_site)])
    async def check():
        return await run(updates.check())

    @r.post("/switch", dependencies=[Depends(same_site)])
    async def switch(body: RoleIn):
        return await run(updates.switch(get_org(), body.role, body.model))

    @r.post("/back", dependencies=[Depends(same_site)])
    async def back(body: RoleIn):
        return await run(updates.back(body.role, body.model))

    @r.post("/not-now", dependencies=[Depends(same_site)])
    async def not_now(body: RoleIn):
        return await run(updates.not_now(body.role, body.model))
    return r
