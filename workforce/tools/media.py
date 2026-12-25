"""Ollama (local LLM) and ComfyUI (image generation) tools."""
from __future__ import annotations

import asyncio
import json
import random
import re
import time
import uuid
from pathlib import Path

import httpx

from ..artifacts import record_from_tool
from ..compute import comfyui_restart_msg
from ..discover import pick_model
from ..local_models import is_off, usable
from .base import I, S, ToolError, make_registry, refuse_boss_answers, safe_path

OLLAMA_TOOLS, otool = make_registry()
COMFY_TOOLS, ctool = make_registry()


def _who(rt) -> str:
    return getattr(getattr(rt, "agent", None), "name", "") or ""


@otool("ask_local_model",
       "Send a prompt to a free local model via Ollama and get its text back. Good for bulk drafting, rewriting, "
       "brainstorming variations and summarizing, so you save paid tokens. Check its output; local models make mistakes.",
       {"prompt": S("The full prompt."), "model": S("Ollama model name. Default: the configured default."),
        "system": S("Optional system prompt.")}, ["prompt"])
async def ask_local_model(rt, args):
    oc = rt.cfg["ollama"]
    model = args.get("model") or oc["default_model"]
    if is_off(oc, model):
        on = usable(oc, sorted({m for h in rt.org.compute.hosts if h.kind == "ollama" and h.up for m in h.models}))
        if args.get("model") or not (other := pick_model(model, on)):
            raise ToolError(f"The boss turned {model} off. Models you can use: {', '.join(on) or 'none'}.")
        model = other
    payload = {"model": model, "prompt": args["prompt"], "stream": False, "options": {"num_ctx": oc.get("num_ctx", 16384)}}
    if args.get("system"):
        payload["system"] = args["system"]
    try:
        async with rt.org.compute.use("ollama", model, on_wait=rt.note_wait, who=_who(rt),
                                      ctx=oc.get("num_ctx", 16384)) as host:
            rt.queued = False
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10)) as c:
                    # A model load or long answer can take minutes: keep showing it, so it isn't taken for stuck.
                    req, t0 = asyncio.ensure_future(c.post(f"{host.url}/api/generate", json=payload)), time.monotonic()
                    try:
                        while not (await asyncio.wait({req}, timeout=15))[0]:
                            rt.note_wait(f"Waiting for the local model {model} on {host.name} ({int(time.monotonic() - t0)} s)")
                            rt.queued = False       # it has the card: this is its own work
                        r = req.result()
                    finally:
                        req.cancel()        # the worker was stopped: nobody reads this any more
                    r.raise_for_status()
                    data = r.json()
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                rt.org.compute.mark_down(host, str(e))
                raise
    except (httpx.HTTPError, RuntimeError) as e:
        raise ToolError(f"Ollama call failed ({model}): {e}")
    rt.add_usage(int(data.get("prompt_eval_count") or 0), int(data.get("eval_count") or 0), local=True)
    return data.get("response", "")


@otool("list_local_models", "List the models installed in Ollama.")
async def list_local_models(rt, args):
    await rt.org.compute.refresh()
    hosts = [h for h in rt.org.compute.hosts if h.kind == "ollama"]
    if not any(h.up for h in hosts):
        raise ToolError("No Ollama machine is reachable: " + "; ".join(f"{h.name}: {h.error}" for h in hosts))
    return "\n".join(f"{h.name} ({h.url}): {', '.join(usable(rt.cfg['ollama'], h.models)) or 'no models'}"
                     for h in hosts if h.up)


_PLACEHOLDER = re.compile(r'("?)\{\{(\w+)(?:\|([^{}"]*))?\}\}("?)')


def render_workflow(template_text: str, values: dict) -> dict:
    """Fill {{placeholders}} in an API-format ComfyUI workflow. "{{x}}" (a whole JSON string) given a number becomes that
    number. {{x|default}} uses the default when no value is given ("{{cfg|1.0}}" becomes the number 1.0)."""
    def fill(m: re.Match) -> str:
        q1, name, default, q2 = m.group(1), m.group(2), m.group(3), m.group(4)
        if name in values:
            v = values[name]
        elif default is not None:
            try:
                v = json.loads(default)
                if not isinstance(v, (int, float)) or isinstance(v, bool):
                    v = default
            except ValueError:
                v = default
        else:
            return m.group(0)       # unknown placeholder: left as it is
        if q1 and q2:
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return str(v)
            return json.dumps(str(v))
        return q1 + json.dumps(str(v))[1:-1] + q2
    return json.loads(_PLACEHOLDER.sub(fill, template_text))


# ------------------------------------------------------------------ what ComfyUI has installed
MODEL_FOLDERS = [("LoRAs", ["loras"]), ("Diffusion models", ["diffusion_models", "unet"]), ("Checkpoints", ["checkpoints"]),
                 ("Text encoders", ["text_encoders", "clip"]), ("VAEs", ["vae"])]


async def comfy_models(c: httpx.AsyncClient, base: str, folders: list[str]) -> list[str]:
    """Files ComfyUI has in a model folder (GET /models/<folder>; older builds call some folders unet and clip)."""
    found: list[str] = []
    for folder in folders:
        try:
            r = await c.get(f"{base}/models/{folder}")
        except httpx.HTTPError:
            continue
        if r.status_code == 200 and isinstance(r.json(), list):
            found += [str(x) for x in r.json() if str(x) not in found]
    if not found and folders[0] == "loras":     # very old builds: no /models route
        from ..discover import parse_checkpoint_list
        try:
            r = await c.get(f"{base}/object_info/LoraLoaderModelOnly")
            if r.status_code == 200:
                found = parse_checkpoint_list(r.json(), "LoraLoaderModelOnly", "lora_name")
        except (httpx.HTTPError, ValueError):
            pass
    return found


async def comfy_samplers(c: httpx.AsyncClient, base: str) -> tuple[list[str], list[str]]:
    from ..discover import parse_checkpoint_list
    try:
        r = await c.get(f"{base}/object_info/KSampler")
        if r.status_code != 200:
            return [], []
        info = r.json()
    except (httpx.HTTPError, ValueError):
        return [], []
    return parse_checkpoint_list(info, "KSampler", "sampler_name"), parse_checkpoint_list(info, "KSampler", "scheduler")


def _short(names: list[str], limit: int = 30) -> str:
    if not names:
        return "none"
    more = f", +{len(names) - limit} more" if len(names) > limit else ""
    return ", ".join(names[:limit]) + more


def _stem(name: str) -> str:
    base = name.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for ext in (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf"):
        if base.endswith(ext):
            return base[: -len(ext)]
    return base


def resolve_name(want: str, have: list[str]) -> str | None:
    """The installed file an agent means: exact, any case, or without folder and extension."""
    if want in have:
        return want
    low = {h.lower(): h for h in have}
    if want.lower() in low:
        return low[want.lower()]
    stems = {_stem(h): h for h in have}
    return stems.get(_stem(want))


@ctool("list_image_models",
       "List what ComfyUI has installed: LoRAs, diffusion models, checkpoints, text encoders, VAEs, samplers and "
       "schedulers. Read-only. Call it before planning art that depends on a particular LoRA or model.",
       {"host": S("Optional: one ComfyUI machine by name. Default: all of them.")})
async def list_image_models(rt, args):
    pool = rt.org.compute
    hosts = [h for h in pool.hosts if h.kind == "comfyui" and (not args.get("host") or args["host"] in (h.name, h.url))]
    if not hosts:
        raise ToolError(f"No ComfyUI machine named {args['host']}." if args.get("host") else "No ComfyUI machines configured.")
    out = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=3)) as c:
        for h in hosts:
            try:
                r = await c.get(f"{h.url}/system_stats")
            except httpx.HTTPError as e:
                out.append(f"{h.name} ({h.url}): not reachable ({type(e).__name__}). Is ComfyUI running?")
                continue
            if r.status_code >= 500:
                out.append(f"{h.name} ({h.url}): {comfyui_restart_msg(h, r.status_code)}")
                continue
            lines = [f"{h.name} ({h.url}):"]
            for label, folders in MODEL_FOLDERS:
                names = await comfy_models(c, h.url, folders)
                lines.append(f"  {label} ({len(names)}): {_short(names)}")
            samplers, schedulers = await comfy_samplers(c, h.url)
            if samplers:
                lines.append(f"  Samplers: {_short(samplers, 50)}")
                lines.append(f"  Schedulers: {_short(schedulers)}")
            out.append("\n".join(lines))
    out.append("Use these exact names in generate_image (loras: [{name, strength}], sampler, scheduler). "
               "Workflow templates: list_workflows.")
    return "\n".join(out)


# ------------------------------------------------------------------ changing any workflow: sampler settings, LoRAs
MODEL_LOADERS = {"UNETLoader", "CheckpointLoaderSimple", "CheckpointLoader", "UnetLoaderGGUF", "UNETLoaderGGUF",
                 "ImageOnlyCheckpointLoader", "DiffusersLoader"}
LOADERS_WITH_CLIP = {"CheckpointLoaderSimple", "CheckpointLoader"}     # outputs: MODEL 0, CLIP 1, VAE 2
SAMPLER_INPUTS = {"KSampler": ("sampler_name", "scheduler", "cfg"), "KSamplerAdvanced": ("sampler_name", "scheduler", "cfg"),
                  "KSamplerSelect": ("sampler_name", None, None), "BasicScheduler": (None, "scheduler", None),
                  "CFGGuider": (None, None, "cfg")}


def set_sampler(workflow: dict, sampler: str | None = None, scheduler: str | None = None, cfg: float | None = None) -> None:
    """Set the sampler, scheduler and CFG on every sampler node of a workflow, whatever its template says."""
    for want, idx, what in ((sampler, 0, "sampler"), (scheduler, 1, "scheduler"), (cfg, 2, "cfg")):
        if want is None:
            continue
        hit = False
        for node in workflow.values():
            key = SAMPLER_INPUTS.get(node.get("class_type", ""), (None, None, None))[idx]
            if key:
                node.setdefault("inputs", {})[key] = want
                hit = True
        if not hit:
            raise ToolError(f"This workflow has no node that takes a {what}, so it can't be set.")


def _consumers(workflow: dict, src: str, out: int) -> list[tuple[dict, str]]:
    return [(node["inputs"], key) for node in workflow.values() for key, v in (node.get("inputs") or {}).items()
            if isinstance(v, list) and len(v) == 2 and str(v[0]) == src and v[1] == out]


def add_loras(workflow: dict, loras: list[dict]) -> None:
    """Put LoRA loaders right after each model loader, for any workflow. A checkpoint whose CLIP feeds the prompt gets
    LoraLoader (model and CLIP); a separate diffusion model gets LoraLoaderModelOnly."""
    sources = [(nid, 0) for nid, n in workflow.items() if n.get("class_type") in MODEL_LOADERS]
    if not sources:     # unknown loader: patch the model where the samplers take it
        links = {(str(n["inputs"]["model"][0]), n["inputs"]["model"][1]) for n in workflow.values()
                 if n.get("class_type") in SAMPLER_INPUTS and isinstance((n.get("inputs") or {}).get("model"), list)}
        sources = sorted(links)
    if not sources:
        raise ToolError("Couldn't find where this workflow loads its model, so LoRAs can't be added to it.")
    ids = iter(str(i) for i in range(1000, 100000) if str(i) not in workflow)
    for src, out in sources:
        model_users = _consumers(workflow, src, out)
        with_clip = workflow[src].get("class_type") in LOADERS_WITH_CLIP if src in workflow else False
        clip_users = _consumers(workflow, src, 1) if with_clip else []
        model, clip = [src, out], [src, 1]
        for lora in loras:
            nid = next(ids)
            strength = float(lora.get("strength", 1.0))
            if clip_users:
                workflow[nid] = {"class_type": "LoraLoader", "inputs": {
                    "lora_name": lora["name"], "strength_model": strength, "strength_clip": strength, "model": model, "clip": clip}}
                clip = [nid, 1]
            else:
                workflow[nid] = {"class_type": "LoraLoaderModelOnly", "inputs": {
                    "lora_name": lora["name"], "strength_model": strength, "model": model}}
            model = [nid, 0]
        for inputs, key in model_users:
            inputs[key] = model
        for inputs, key in clip_users:
            inputs[key] = clip


async def check_image_args(hosts: list, args: dict) -> tuple[list, list[dict]]:
    """Which ComfyUI machines have the asked-for LoRAs, sampler and scheduler, with the LoRAs' exact file names.
    Raises a ToolError naming what is installed when none has them."""
    loras = args.get("loras") or []
    if isinstance(loras, (str, dict)):
        loras = [loras]
    loras = [{"name": x} if isinstance(x, str) else dict(x) for x in loras]
    for x in loras:
        if not x.get("name"):
            raise ToolError("Each LoRA needs a name, e.g. loras: [{\"name\": \"my_style.safetensors\", \"strength\": 0.8}].")
        try:
            x["strength"] = float(x.get("strength", 1.0))
        except (TypeError, ValueError):
            raise ToolError(f"LoRA strength must be a number, got {x.get('strength')!r}.")
    if not loras and not args.get("sampler") and not args.get("scheduler"):
        return hosts, loras
    ok, why, resolved = [], [], loras
    async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=3)) as c:
        for h in hosts:
            problems = []
            if loras:
                have = await comfy_models(c, h.url, ["loras"])
                fixed = []
                for x in loras:
                    name = resolve_name(x["name"], have)
                    if name is None:
                        problems.append(f"LoRA '{x['name']}' isn't installed on ComfyUI ({h.name}). "
                                        f"Installed LoRAs: {_short(have)}.")
                    else:
                        fixed.append({**x, "name": name})
            if args.get("sampler") or args.get("scheduler"):
                samplers, schedulers = await comfy_samplers(c, h.url)
                if args.get("sampler") and samplers and args["sampler"] not in samplers:
                    problems.append(f"Sampler '{args['sampler']}' isn't available. Samplers: {_short(samplers, 50)}.")
                if args.get("scheduler") and schedulers and args["scheduler"] not in schedulers:
                    problems.append(f"Scheduler '{args['scheduler']}' isn't available. Schedulers: {_short(schedulers)}.")
            if problems:
                why += problems
            else:
                ok.append(h)
                if loras:
                    resolved = fixed
    if not ok:
        raise ToolError(" ".join(dict.fromkeys(why)) + (" Use list_image_models to see what's installed. Don't download "
                        "a LoRA yourself: try without it, or if you really need it, ask your boss once, naming the exact "
                        "file, where it comes from and its size." if loras else ""))
    return ok, resolved


@ctool("list_workflows", "List the ComfyUI workflow templates available to generate_image.")
async def list_workflows(rt, args):
    d = Path(rt.cfg["comfyui"]["workflows_dir"])
    files = sorted(p.name for p in d.glob("*.json")) if d.exists() else []
    return "\n".join(files) or "No workflows found."


@ctool("generate_image",
       "Generate an image with the local ComfyUI server and save it into the workspace. Write a detailed visual prompt.",
       {"prompt": S("Positive prompt describing the image."), "output_path": S("Where to save, e.g. 'art/hero.png'."),
        "negative_prompt": S("Things to avoid."), "width": I("Pixels. Default 1024."), "height": I("Pixels. Default 1024."),
        "steps": I("Sampler steps. Default 25."), "seed": I("Seed; random if omitted."),
        "workflow": S("Workflow template file name from list_workflows. Default: the configured default."),
        "sampler": S("Optional sampler, e.g. euler, er_sde, dpmpp_2m. Default: the workflow's."),
        "scheduler": S("Optional scheduler, e.g. simple, normal, karras. Default: the workflow's."),
        "cfg": {"type": "number", "description": "Optional CFG scale. Default: the workflow's (turbo models want about 1)."},
        "loras": {"type": "array", "description": "Optional LoRAs to apply, from list_image_models.",
                  "items": {"type": "object", "properties": {"name": S("LoRA file name."),
                                                             "strength": {"type": "number", "description": "Default 1.0."}},
                            "required": ["name"]}}},
       ["prompt", "output_path"])
async def generate_image(rt, args):
    cc = rt.cfg["comfyui"]
    wf_path = Path(cc["workflows_dir"]) / (args.get("workflow") or cc["default_workflow"])
    if not wf_path.is_file():
        raise ToolError(f"Workflow {wf_path.name} not found. Use list_workflows.")
    out = safe_path(rt.org.root, args["output_path"])
    refuse_boss_answers(rt, args["output_path"])
    values = {
        "prompt": args["prompt"], "negative": args.get("negative_prompt", "blurry, low quality, watermark, text"),
        "width": int(args.get("width", 1024)), "height": int(args.get("height", 1024)),
        "steps": int(args.get("steps", 25)), "seed": int(args.get("seed", random.randint(1, 2**31 - 1))),
        "checkpoint": cc["checkpoint"],
    }
    for k in ("sampler", "scheduler"):
        if args.get(k):
            values[k] = str(args[k])
    if args.get("cfg") is not None:
        try:
            values["cfg"] = float(args["cfg"])
        except (TypeError, ValueError):
            raise ToolError(f"cfg must be a number, got {args['cfg']!r}.")
    workflow = render_workflow(wf_path.read_text(encoding="utf-8"), values)
    pool = rt.org.compute
    # Fail in seconds, before the GPU is cleared for this job, when ComfyUI is down or broken.
    ready, why = await pool.comfyui_ready(cc.get("host"))
    wait_s = float(rt.org.cfg["limits"].get("local_outage_wait_s", 120) or 0)
    if (not ready and wait_s and "needs a restart" not in (why or "")
            and await pool.wait_until_up("comfyui", wait_s, rt.note_wait, pin=cc.get("host"))):
        ready, why = await pool.comfyui_ready(cc.get("host"))   # it came back (or was started): check it properly
    if not ready:
        raise ToolError(why or "No ComfyUI machine is reachable.")
    ready, loras = await check_image_args(ready, args)
    set_sampler(workflow, values.get("sampler"), values.get("scheduler"), values.get("cfg"))
    if loras:
        add_loras(workflow, loras)
    not_ready = {h.name for h in pool.candidates("comfyui", pin=cc.get("host"))} - {h.name for h in ready}
    try:
        async with pool.use("comfyui", pin=cc.get("host"), on_wait=rt.note_wait, exclude=not_ready, who=_who(rt)) as host:
            base = host.url
            rt.queued = False
            rt.note_activity(f"Rendering on {host.name}")
            async with httpx.AsyncClient(timeout=30) as c:
                r = await c.post(f"{base}/prompt", json={"prompt": workflow, "client_id": getattr(pool, "client_id", uuid.uuid4().hex)})
                if r.status_code >= 500:
                    pool.mark_down(host, comfyui_restart_msg(host, r.status_code))
                    raise ToolError(comfyui_restart_msg(host, r.status_code))
                if r.status_code != 200:
                    raise ToolError(f"ComfyUI rejected the workflow: {r.text[:800]}")
                prompt_id = r.json()["prompt_id"]
                pool.note_our_prompt(prompt_id)     # so it isn't taken for an image job outside Workforce
                rt.note_activity(f"ComfyUI rendering {args['output_path']}")
                deadline = time.time() + int(cc["timeout_s"])
                entry = None
                errors = 0
                while time.time() < deadline:
                    h = await c.get(f"{base}/history/{prompt_id}")
                    errors = errors + 1 if h.status_code >= 500 else 0
                    if errors >= 3:      # ComfyUI crashed mid-job: it answers 500 to everything until restarted
                        pool.mark_down(host, comfyui_restart_msg(host, h.status_code))
                        raise ToolError(comfyui_restart_msg(host, h.status_code))
                    data = h.json() if h.status_code == 200 else {}
                    if prompt_id in data:
                        entry = data[prompt_id]
                        break
                    rt.touch()
                    await asyncio.sleep(1.5)
                if entry is None:
                    raise ToolError(f"ComfyUI timed out after {cc['timeout_s']}s.")
                status = entry.get("status", {})
                if status.get("status_str") == "error":
                    raise ToolError(f"ComfyUI error: {json.dumps(status.get('messages', []))[:800]}")
                images = [img for node in entry.get("outputs", {}).values() for img in node.get("images", [])]
                if not images:
                    raise ToolError("ComfyUI finished but produced no images. Check the workflow's SaveImage node.")
                saved = []
                for i, img in enumerate(images):
                    v = await c.get(f"{base}/view", params={"filename": img["filename"], "subfolder": img.get("subfolder", ""),
                                                            "type": img.get("type", "output")})
                    v.raise_for_status()
                    target = out if i == 0 else out.with_name(f"{out.stem}_{i}{out.suffix or '.png'}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(v.content)
                    record_from_tool(rt, target)
                    saved.append(target.relative_to(rt.org.root).as_posix())
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise ToolError(f"ComfyUI unreachable: {e}")
    except (httpx.HTTPError, RuntimeError) as e:
        raise ToolError(f"ComfyUI error: {e}")
    return f"Saved {len(saved)} image(s): {', '.join(saved)} (seed {values['seed']})."
