"""The Ollama models on this computer: what each one takes, whether staff may use it, and removing it.

- Space: from Ollama's own list. Copies of one model (the "-ctx64k" ones Workforce makes for Hermes) share a single
  download, so it is counted once.
- Graphics memory: an estimate from the model's size and shape and the context size it runs with (the Hermes card's
  warning uses the same one); what Ollama reports instead while the model is loaded, unless that is clearly wrong (it can
  leave the model's weights out). When Ollama doesn't tell enough, nothing is claimed about whether it fits.
- Turned off or uninstalled on the Settings page: saved in models.yaml next to the config, for every business. A model that
  is off stays on disk but no tier runs it, nor a Workforce copy of it. One that is off or was uninstalled is never
  downloaded again by Workforce itself, only when you ask for it.
"""
from __future__ import annotations

import asyncio
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import yaml

from . import net
from . import errorlog, installer as inst
from .discover import is_local_url, pick_model

CHOICES_FILE = "models.yaml"
COPY = re.compile(r"^(.+)-ctx\d+k:(.+)$")     # a long-memory copy, as agent_setup.make_ctx_model names it
GIB = 2 ** 30
RUN_EXTRA = 0.5 * GIB          # working memory next to the weights and the context
KV_TYPES = {"q8_0": 0.5, "q4_0": 0.25}        # OLLAMA_KV_CACHE_TYPE: context memory compared with the default
# Models that keep the whole context in every Nth layer only and a short window in the rest, without saying so in /api/show.
FULL_EVERY = {"gemma2": 2, "gemma3": 6, "gptoss": 2, "gpt-oss": 2}


class Refused(Exception):
    """A change that can't be made, with the reason in plain words."""


# --------------------------------------------------------------------------- names, and what the boss turned off
def full(model: str) -> str:
    """'ollama/llama3' -> 'llama3:latest', the way Ollama lists it."""
    m = (model or "").strip().removeprefix("ollama/")
    return m if not m or ":" in m else m + ":latest"


def copy_of(model: str) -> str:
    """The model that a Workforce long-memory copy was made from, else ''."""
    m = COPY.match(full(model))
    return f"{m[1]}:{m[2]}" if m else ""


def _covers(names, model: str) -> bool:
    return full(model) in names or copy_of(model) in names


def is_off(ollama_cfg: dict, model: str) -> bool:
    """Turned off on the Settings page: itself, or the model it is a copy of."""
    return _covers(ollama_cfg.get("models_off") or [], model)


def usable(ollama_cfg: dict, models: list[str]) -> list[str]:
    return [m for m in models if not is_off(ollama_cfg, m)]


def no_auto_download(cfg: dict, model: str) -> str:
    """Why Workforce must not download this model by itself, or ''."""
    oc = cfg.get("ollama") or {}
    how = "uninstalled" if _covers(oc.get("models_removed") or [], model) else "turned off" if is_off(oc, model) else ""
    return (f"{full(model)} was {how} on the Settings page, so Workforce doesn't download it by itself. Download it, or "
            "another model, under Models for Ollama, then try again.") if how else ""


def read_choices(path: Path) -> dict:
    """{'models_off': [...], 'models_removed': [...]} as saved from the Settings page (empty when there's no such file)."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        data = None
    data = data if isinstance(data, dict) else {}
    return {k: [full(str(m)) for m in (data.get(k) if isinstance(data.get(k), list) else [])]
            for k in ("models_off", "models_removed")}


def copies_off(cfg: dict, hosts: list, model: str) -> list[str]:
    """Installed copies of a model that was turned off. They must stay off, by their own name, when it is uninstalled."""
    name = full(model)
    if name not in (cfg["ollama"].get("models_off") or []):
        return []
    have = demo_names(cfg) if cfg.get("mock_mode") else {m for h in hosts if h.kind == "ollama" for m in h.models}
    return sorted(m for m in have if copy_of(m) == name)


def choose(cfgs: list[dict], model: str, off: bool | None = None, removed: bool | None = None) -> None:
    """Remember that a model is off (or on), or was uninstalled (or is wanted again). The demo saves nothing."""
    name = full(model)
    oc = cfgs[0]["ollama"]
    new = {}
    for key, want in (("models_off", off), ("models_removed", removed)):
        have = [m for m in oc.get(key) or [] if want is None or m != name]
        new[key] = sorted({*have, name}) if want else have
    for cfg in cfgs:
        cfg["ollama"].update({k: list(v) for k, v in new.items()})
    if cfgs[0].get("mock_mode"):
        return
    from .config import ROOT
    p = cfgs[0].get("config_path")
    ((Path(p).parent if p else ROOT) / CHOICES_FILE).write_text(
        "# Saved from the Settings page: Ollama models staff don't use, and ones you uninstalled (never downloaded again by "
        "Workforce itself).\n" + yaml.safe_dump(new), encoding="utf-8")


# --------------------------------------------------------------------------- who runs what
def tier_model(tc: dict, key: str) -> str:
    prov, m = tc.get("real_provider", tc.get("provider")), str(tc.get(key) or "")
    if prov == "ollama" or (prov == "cli_agent" and m.startswith("ollama/")):
        return full(m)
    return ""


def tiers_on(cfg: dict) -> dict[str, list[str]]:
    return {full(m): tiers for m, tiers in inst.tiers_using(cfg).items()}


def agents_on(cfg: dict) -> dict[str, str]:
    """{model: agent} for OpenClaw and Hermes when they run on the model in their own settings (no model on the tier)."""
    from . import agent_setup
    if cfg.get("mock_mode"):
        return {full(DEMO_HERMES): "Hermes"}
    out = {}
    for tc in cfg.get("tiers", {}).values():
        agent = tc.get("agent")
        if agent not in agent_setup.AGENTS or not (cfg.get("detected_agents") or {}).get(agent):
            continue
        name = str(tc.get("model") or "")
        try:
            if name:
                name = "" if name.startswith("ollama/") else name      # ollama/...: Workforce picks it, like any tier's
            elif agent == "hermes":
                data = yaml.safe_load(agent_setup.hermes_config().read_text(encoding="utf-8"))
                m = data.get("model") if isinstance(data, dict) else ""
                name = str((m.get("default") if isinstance(m, dict) else m) or "")
            else:
                m = re.search(r'"primary"\s*:\s*"ollama/([^"]+)"', agent_setup.openclaw_config().read_text(encoding="utf-8"))
                name = m[1] if m else ""
        except (OSError, ValueError, yaml.YAMLError):
            name = ""
        if name:
            out[full(name)] = inst.CATALOG[agent]["name"].removesuffix(" Agent")
    return out


def moves(cfg: dict, gone, left: list[str]) -> tuple[dict[str, str], list[str]]:
    """When the models `gone(name)` can't be used: {tier: the model it runs instead}, and the tiers with none."""
    out, stuck = {}, []
    for tier, tc in cfg["tiers"].items():
        now = tier_model(tc, "model")
        if not now or not gone(now):
            continue
        want = tier_model(tc, "wanted_model") or now
        use = full(want) if full(want) in left else pick_model(want, left)
        if use:
            out[tier] = use
        else:
            stuck.append(tier)
    return out, stuck


def moves_text(m: dict[str, str], done: bool = False) -> str:
    by: dict[str, list[str]] = {}
    for tier, model in m.items():
        by.setdefault(model, []).append(tier)
    return " ".join(f"Your {_tiers(t)} {'will use' if not done else 'use' if len(t) > 1 else 'uses'} {model} instead."
                    for model, t in by.items())


def _tiers(names: list[str]) -> str:
    return f"{', '.join(names)} tier{'s' * (len(names) > 1)}"


def _known(cfg: dict, hosts: list, skip: tuple = ()) -> list[str]:
    """Models on the machines that answer; skip: (machine, model) that is about to go."""
    if cfg.get("mock_mode"):
        return [m for m in demo_names(cfg) if m != (skip[1] if skip else "")]
    ol = [h for h in hosts if h.kind == "ollama"]
    return sorted({m for h in ([h for h in ol if h.up] or ol) for m in h.models if (h.name, full(m)) != skip})


def if_off(cfg: dict, hosts: list, model: str, agents: dict | None = None) -> dict:
    """What turning a model off does: {'text': who uses what instead, 'problem': why it can't be turned off}."""
    off = {full(model)}
    left = [m for m in usable(cfg["ollama"], _known(cfg, hosts)) if not _covers(off, m)]
    new, stuck = moves(cfg, lambda m: _covers(off, m), left)
    problem = ""
    own = next(((m, a) for m, a in (agents_on(cfg) if agents is None else agents).items() if _covers(off, m)), None)
    if stuck:
        problem = f"Your {_tiers(stuck)} would have no local model left. Turn on or download another model first."
    elif own:
        which = "it" if own[0] == full(model) else f"{own[0]}, a copy of it"
        first = ("Choose another model on the Hermes card under Agent programs first" if own[1] == "Hermes" else
                 f"Give {own[1]} another model first")
        problem = f"{own[1]} is set up to run on {which}. {first}, then turn this one off."
    return {"text": moves_text(new), "problem": problem}


# --------------------------------------------------------------------------- how much memory
def window(info: dict) -> int:
    """The longest context the model can use, or 0 when /api/show doesn't say. Ollama never runs it with more."""
    return next((v for k, v in info.items() if k.endswith(".context_length") and isinstance(v, int)), 0)


def context_memory(info: dict, ctx: int) -> float | None:
    """Bytes of graphics memory for a context of `ctx` tokens, from /api/show's model_info. None when it doesn't say."""
    ctx = min(ctx, window(info) or ctx)
    arch = info.get("general.architecture", "")

    def get(key, default=None):
        return info.get(f"{arch}.{key}", default)
    try:
        layers, heads = int(get("block_count")), get("attention.head_count")
        heads = max(heads) if isinstance(heads, list) else int(heads)
        kv = get("attention.head_count_kv", heads)
        size = int(get("embedding_length")) // heads
        k, v = int(get("attention.key_length") or size), int(get("attention.value_length") or size)
        near = int(get("attention.sliding_window") or 0)
        pattern = get("attention.sliding_window_pattern") or FULL_EVERY.get(arch)
        if 0 < near < ctx and not pattern:
            return None           # some layers keep less, but not which ones
        every = int(get("full_attention_interval") or 1)       # mixed models: only one layer in N keeps the context
        total = 0
        for i in range(layers):
            if (i + 1) % every:
                continue
            n = kv[i] if isinstance(kv, list) else int(kv)
            short = 0 < near < ctx and bool(pattern[i] if isinstance(pattern, list) else (i + 1) % int(pattern))
            kk, vv = ((int(get("attention.key_length_swa") or k), int(get("attention.value_length_swa") or v)) if short
                      else (k, v))
            total += n * (kk + vv) * (near if short else ctx) * 2
        return float(total)
    except (TypeError, ValueError, IndexError, ZeroDivisionError):
        return None


def estimate(cfg: dict, size: int, info: dict, ctx: int) -> float | None:
    """Graphics memory to run a model: its weights, its context and some working memory. None when that isn't known."""
    kv = context_memory(info, ctx)
    if kv is None or size < 1e6:         # no size: a model that runs on Ollama's own servers
        return None
    env = {**os.environ, **{k: str(v or "") for k, v in ((cfg.get("ollama") or {}).get("env") or {}).items()}}
    return size + kv * KV_TYPES.get(env.get("OLLAMA_KV_CACHE_TYPE", ""), 1.0) + RUN_EXTRA


def fit(need: float | None, card: int | None) -> str:
    """fits | tight | big (part of it runs in slower system memory), or '' when the need or the card isn't known."""
    return "" if not card or need is None else "fits" if need <= 0.9 * card else "tight" if need <= card else "big"


_card: list = []


def card_memory() -> int | None:
    """This computer's graphics memory in bytes, from the driver. None when it can't be told. Looked up once."""
    if not _card:
        try:
            _card.append(_read_card())
        except Exception as e:  # noqa: BLE001 - only a hint on the Settings page
            errorlog.note("reading the graphics card's memory", e)
            _card.append(None)
    return _card[0]


def _read_card() -> int | None:
    return max(_adapter_sizes(), default=None)


def cpu_only_mac() -> bool:
    """Be conservative when Python reports Intel, including under translation."""
    return sys.platform == "darwin" and platform.machine().lower() not in ("arm64", "aarch64")


def _adapter_sizes() -> list[int]:
    if sys.platform == "darwin":
        if cpu_only_mac():
            return []  # System RAM is not an Intel Mac's graphics budget.
        return [int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") * 0.75)]
    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"], timeout=10,
                                 capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        mib = [int(x) for x in out.split() if x.isdigit()]
        if mib:
            return [size * 2 ** 20 for size in mib]
    sizes = []
    if os.name == "nt":
        import winreg
        root = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        for i in range(30):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"{root}\{i:04d}") as k:
                    val = winreg.QueryValueEx(k, "HardwareInformation.qwMemorySize")[0]
                    sizes.append(int.from_bytes(val, "little") if isinstance(val, bytes) else int(val))
            except OSError:
                continue
    else:
        sizes += [int(p.read_text()) for p in Path("/sys/class/drm").glob("card*/device/mem_info_vram_total")]
    return sizes


# --------------------------------------------------------------------------- asking Ollama
_shown: dict[tuple, dict] = {}      # (address, model, digest) -> what /api/show said; a digest never changes


def _read_show(d: dict) -> dict:
    """What matters in /api/show: the shape, the context size saved in the model, and which download it runs."""
    info = {k: v for k, v in (d.get("model_info") or {}).items() if not k.startswith("tokenizer.")}
    ctx = re.search(r"^num_ctx\s+(\d+)", str(d.get("parameters") or ""), re.M)
    blob = re.search(r"^FROM .*(sha256[-:][0-9a-f]{64})", str(d.get("modelfile") or ""), re.M)
    return {"info": info, "ctx": int(ctx[1]) if ctx else 0, "blob": blob[1] if blob else ""}


async def look(cfg: dict, url: str) -> dict | None:
    """{'tags': {model: row}, 'loaded': {model: row}, 'show': {model: ...}} from one Ollama; None when it doesn't answer."""
    if cfg.get("mock_mode"):
        return demo(cfg)
    try:
        async with net.client(timeout=httpx.Timeout(4, connect=2)) as c:
            r = await c.get(f"{url}/api/tags")
            r.raise_for_status()
            tags = {m["name"]: m for m in r.json().get("models") or [] if m.get("name")}

            async def show(name: str, row: dict) -> dict:
                key = (url, name, row.get("digest"))
                if key not in _shown:
                    try:
                        s = await c.post(f"{url}/api/show", json={"model": name})
                        s.raise_for_status()
                        got = _read_show(s.json())
                    except (httpx.HTTPError, ValueError, AttributeError):
                        return _read_show({})
                    if not row.get("digest"):
                        return got
                    _shown[key] = got
                return _shown[key]
            shows = await asyncio.gather(*(show(n, m) for n, m in tags.items()))
            try:
                ps = (await c.get(f"{url}/api/ps")).json().get("models") or []
            except (httpx.HTTPError, ValueError, AttributeError):
                ps = []
            return {"tags": tags, "show": dict(zip(tags, shows)), "loaded": {m.get("name") or m.get("model"): m for m in ps}}
    except (httpx.HTTPError, ValueError, AttributeError, TypeError):
        return None


def sharing(seen: dict) -> dict[str, list[str]]:
    """{model: every installed model that runs the same download, itself included}."""
    tags, groups = seen["tags"], {}

    def key(name: str) -> str:
        parent = str((tags[name].get("details") or {}).get("parent_model") or "")
        return (seen["show"].get(name) or {}).get("blob") or next((p for p in (copy_of(name), parent) if p in tags), name)
    for name in tags:
        groups.setdefault(key(name), []).append(name)
    return {n: g for g in groups.values() for n in g}


def _size(seen: dict, name: str) -> int:
    return int(seen["tags"][name].get("size") or 0)


def frees(seen: dict, name: str) -> int:
    """Disk space that comes free when this model goes: nothing while a copy still needs the download."""
    others = [_size(seen, n) for n in sharing(seen).get(name, [name]) if n != name]
    left = _size(seen, name) - max(others, default=0)
    return left if left > 1e6 else 0


def total_size(seen: dict) -> int:
    return sum(max(_size(seen, n) for n in g) for g in {id(g): g for g in sharing(seen).values()}.values())


def _context(cfg: dict, name: str, shown: dict) -> int:
    """The context size it runs with here: the largest its tiers ask for, or the one saved in the model."""
    oc = cfg.get("ollama") or {}
    asked = [int(tc.get("num_ctx") or oc.get("num_ctx", 16384)) for tc in cfg["tiers"].values()
             if tier_model(tc, "model") == full(name)]
    ctx = max([*asked, shown["ctx"]]) or int(oc.get("num_ctx", 16384))
    return min(ctx, window(shown["info"]) or ctx)


def memory_need(cfg: dict, seen: dict, name: str, card: int | None) -> dict | None:
    """{'gb', 'ctx', 'loaded', 'estimate', 'part', 'spill', 'fit'}: what it uses now when loaded, else what it would need
    (part: without its context, when Ollama doesn't say how much that takes)."""
    size, shown = _size(seen, name), seen["show"].get(name) or _read_show({})
    if size < 1e6:                    # no size, or a model that runs on Ollama's own servers
        return None
    ps = seen["loaded"].get(name) or {}
    real = int(ps.get("size") or 0)
    # Ollama can report only the context and leave out the weights (1.5 GB for an 8 GB model): then keep the estimate.
    if real >= 0.75 * size:
        spill = real - int(ps.get("size_vram") or 0)
        return {"gb": round(real / GIB, 1), "ctx": int(ps.get("context_length") or 0) or None, "loaded": True,
                "estimate": False, "spill": round(spill / GIB, 1) if spill > 0.02 * real else 0,
                "fit": "big" if spill > 0.02 * real else fit(real, card)}
    ctx = int(ps.get("context_length") or 0) or _context(cfg, name, shown)
    need = estimate(cfg, size, shown["info"], ctx)
    return {"gb": round((need or size + RUN_EXTRA) / GIB, 1), "ctx": ctx, "loaded": bool(ps), "estimate": True,
            "part": need is None, "spill": 0, "fit": fit(need, card) or ("big" if never_fits(size, card) else "")}


def never_fits(size: int, card: int | None) -> bool:
    """The weights alone are more than the graphics card has, whatever the context takes."""
    return bool(card) and size + RUN_EXTRA > card


async def overview(cfg: dict, hosts: list) -> dict:
    """For the Settings page: every installed model on every machine, and what each machine's models take together."""
    ol = [h for h in hosts if h.kind == "ollama"]
    looks = await asyncio.gather(*(look(cfg, h.url) if h.up is not False or cfg.get("mock_mode") else _none() for h in ol))
    tiers, agents, rows, disks = tiers_on(cfg), agents_on(cfg), [], {}
    card = DEMO_CARD if cfg.get("mock_mode") else await asyncio.to_thread(card_memory)
    standing = {}
    for tier, tc in cfg["tiers"].items():
        if tc.get("wanted_model") and is_off(cfg["ollama"], tier_model(tc, "wanted_model")):
            standing.setdefault(tier_model(tc, "wanted_model"), {})[tier] = tier_model(tc, "model")
    for h, seen in zip(ol, looks):
        here = card if is_local_url(h.url) else None
        same = sharing(seen) if seen else {}
        for name in sorted(seen["tags"]) if seen else h.models:
            off = is_off(cfg["ollama"], name)
            rows.append({"model": name, "host": h.name, "used_by": tiers.get(full(name), []), "agent": agents.get(full(name), ""),
                         "on": not off, "off_with": copy_of(name) if off and full(name) not in cfg["ollama"].get("models_off", []) else "",
                         "instead": moves_text(standing.get(full(name), {}), done=True) if off else "",
                         "if_off": if_off(cfg, hosts, name, agents) if not off else None,
                         "copy": bool(copy_of(name)), "shares_with": [n for n in same.get(name, []) if n != name],
                         "disk_gb": round(_size(seen, name) / 1e9, 1) if seen and _size(seen, name) else None,
                         "memory": memory_need(cfg, seen, name, here) if seen else None})
        disks[h.name] = {"disk_gb": round(total_size(seen) / 1e9, 1) if seen else None,
                         "card_gb": round(here / GIB) if here else None}
    return {"installed": rows, "machines": disks}


async def _none() -> None:
    return None


# --------------------------------------------------------------------------- uninstalling
def in_use(cfg: dict, compute, host, model: str, loaded: bool) -> bool:
    """Is running (or waiting) work using this model on this machine now?"""
    name = full(model)
    g = compute._shared_lease(host)
    if g is not None and any(k[0] == name for keys in (g.active_keys, g.waiting_keys, g.long_keys) for k in keys):
        return True
    if (g is None or not (g.active_keys or g.waiting_keys)) and (host.inflight or host.queued) and (loaded or name in tiers_on(cfg)):
        return True           # no list of models is kept for a card that isn't shared
    local_agents = compute.local_runs or (g.long if g is not None else 0)     # OpenClaw or Hermes is working
    return bool(local_agents and (name in agents_on(cfg) or any(
        tier_model(tc, "model") == name for tc in cfg["tiers"].values() if tc.get("agent"))))


def check_uninstall(cfg: dict, compute, host, model: str, seen: dict, jobs) -> str:
    """What to ask before uninstalling. Raises Refused when it can't be done now."""
    name = full(model)
    for j in jobs.items.values():
        if j.status not in ("running", "window"):
            continue
        if j.kind == "model" and full(j.target) == name and j.host in (None, host.name):
            raise Refused(f"{name} is being downloaded right now. Wait until that's done.")
        if j.kind == "setup":
            raise Refused("OpenClaw or Hermes is being set up right now, which needs the models. Wait until that's done.")
    if in_use(cfg, compute, host, model, name in {full(m) for m in seen["loaded"]}):
        raise Refused(f"{name} is in use by running work. Wait until that's done, or turn it off first, so staff move to "
                      "another model.")
    known = _known(cfg, compute.hosts, skip=(host.name, name))
    left, lines = usable(cfg["ollama"], known), []
    new, stuck = moves(cfg, lambda m: m == name and name not in known, left)
    if stuck and any("embed" not in m.lower() for m in known):
        raise Refused(f"Your {_tiers(stuck)} would be left with only models that are turned off. Turn one on first.")
    gb = frees(seen, model)
    others = [n for n in sharing(seen).get(model, []) if n != model]
    if gb:
        lines.append(f"This frees {gb / 1e9:.1f} GB of disk space.")
    elif others:
        lines.append(f"This frees no disk space: {', '.join(others)} share{'s' * (len(others) == 1)} the same download. "
                     f"Uninstall {'that' if len(others) == 1 else 'those'} too to free {_size(seen, model) / 1e9:.1f} GB.")
    if new:
        lines.append(f"Staff use it now. {moves_text(new)}")
    if stuck:
        lines.append(f"Your {_tiers(stuck)} use{'s' * (len(stuck) == 1)} it, and there is no other local model: staff on "
                     f"{'it' if len(stuck) == 1 else 'them'} can't work until you download one.")
    if (agent := agents_on(cfg).get(name)) and name not in known:
        lines.append(f"{agent} is set up to run on it and won't work until you "
                     + ("choose another model on its card." if agent == "Hermes" else f"give {agent} another model."))
    if not any(h is not host and model in h.models for h in compute.hosts) and (kept := copies_off(cfg, compute.hosts, name)):
        lines.append(f"{', '.join(kept)} stay{'s' * (len(kept) == 1)} turned off; you can switch "
                     f"{'it' if len(kept) == 1 else 'them'} on separately.")
    lines.append("To get it back, set up Hermes again: Workforce then makes this copy again." if copy_of(name) else
                 "To get it back you have to download it again.")
    where = "this computer" if is_local_url(host.url) else host.name
    return f"Uninstall {model} from {where}?\n\n" + "\n".join(lines)


async def delete(cfg: dict, compute, host, model: str, loaded: bool) -> None:
    """Delete a model through Ollama, unloading it first if it sits in memory with no work. Raises Refused."""
    if cfg.get("mock_mode"):
        return
    try:
        async with net.client(timeout=httpx.Timeout(60, connect=3)) as c:
            if loaded:
                await c.post(f"{host.url}/api/generate", json={"model": model, "keep_alive": 0})
                if in_use(cfg, compute, host, model, loaded):
                    raise Refused(f"{full(model)} was just taken into use by running work. Try again when that's done.")
            r = await c.request("DELETE", f"{host.url}/api/delete", json={"model": model, "name": model})
            if r.status_code >= 400 and r.status_code != 404:       # 404: already gone
                raise Refused(f"Ollama refused: {r.text[:300]}")
    except httpx.HTTPError as e:
        raise Refused(f"Couldn't reach Ollama at {host.url} ({type(e).__name__}). Is it running?") from e


# --------------------------------------------------------------------------- the demo's models
DEMO_CARD = 16 * GIB
DEMO_HERMES = "qwen3.5-ctx64k:9b"
_DEMO = {   # model: (size, blob, context saved in it, layers, heads, context heads, width)
    "llama3.1:8b": (4_920_000_000, "a", 0, 32, 32, 8, 4096),
    "qwen2.5-coder:14b": (8_990_000_000, "b", 0, 48, 40, 8, 5120),
    "qwen2.5:32b-instruct": (19_850_000_000, "c", 0, 64, 40, 8, 5120),
    "qwen3.5:9b": (6_550_000_000, "d", 0, 32, 16, 4, 4096),
    DEMO_HERMES: (6_550_000_016, "d", 65536, 32, 16, 4, 4096),
}


def demo_names(cfg: dict) -> list[str]:
    return [m for m in _DEMO if m not in (cfg["ollama"].get("models_removed") or [])]


def demo(cfg: dict) -> dict:
    """What Ollama would answer, for demo mode: the real one is never asked or changed."""
    rows = {m: _DEMO[m] for m in demo_names(cfg)}
    show = {m: {"blob": b, "ctx": ctx, "info": {"general.architecture": "x", "x.block_count": n, "x.attention.head_count": h,
                                                "x.attention.head_count_kv": kv, "x.embedding_length": w,
                                                "x.full_attention_interval": 4 if m.startswith("qwen3.5") else 1}}
            for m, (_, b, ctx, n, h, kv, w) in rows.items()}
    loaded = {"qwen2.5-coder:14b": {"size": 12_900_000_000, "size_vram": 12_900_000_000, "context_length": 16384}}
    return {"tags": {m: {"size": r[0]} for m, r in rows.items()}, "show": show,
            "loaded": {m: v for m, v in loaded.items() if m in rows}}
