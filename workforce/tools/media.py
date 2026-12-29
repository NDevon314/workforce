"""Ollama (local LLM) and ComfyUI (image generation) tools."""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import httpx

from .. import net
from ..artifacts import record_from_tool
from ..compute import comfyui_restart_msg
from ..discover import pick_model
from ..local_models import is_off, usable
from .base import I, S, ToolError, make_registry, refuse_boss_answers, safe_path

OLLAMA_TOOLS, otool = make_registry()
COMFY_TOOLS, ctool = make_registry()


LOOK_S = 5       # how often to ask where a picture is in ComfyUI's queue
STOP_LOOKS = 15  # and how often, a second apart, to see whether a stopped one is gone


async def _place(c: httpx.AsyncClient, base: str, prompt_id: str) -> tuple[bool, int] | None:
    """Our picture in ComfyUI's queue: does it render, and how many go first? None: not there, or it doesn't say."""
    try:
        r = await c.get(f"{base}/queue")
        q = r.json() if r.status_code == 200 else {}
        if any(i[1] == prompt_id for i in q.get("queue_running") or []):
            return True, 0
        line = sorted(i for i in q.get("queue_pending") or [])        # by number: ComfyUI's own order
        return next(((False, n + len(q.get("queue_running") or [])) for n, i in enumerate(line) if i[1] == prompt_id), None)
    except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return None


async def _take_back(base: str, prompt_id: str) -> bool:
    """Nobody waits for this picture any more. Left in the queue it would keep the card busy for nothing, while local
    models load beside it, and the next try would wait behind it. True when ComfyUI took it out or stopped it."""
    try:
        async with net.client(timeout=10) as c:
            await c.post(f"{base}/queue", json={"delete": [prompt_id]})
            asked = False
            for n in range(STOP_LOOKS):                 # a render stops between two steps, not at once
                if n:
                    await asyncio.sleep(1)
                r = await c.get(f"{base}/queue")
                q = r.json() if r.status_code == 200 else None
                if not isinstance(q, dict) or not all(isinstance(q.get(k), list) for k in ("queue_running", "queue_pending")):
                    continue                            # no real answer: nobody knows yet
                if any(x[1] == prompt_id for x in q["queue_running"]):
                    if not asked:                       # ours only, never someone else's
                        asked = (await c.post(f"{base}/interrupt", json={"prompt_id": prompt_id})).status_code == 200
                elif not any(x[1] == prompt_id for x in q["queue_pending"]):
                    return True
    except (httpx.HTTPError, ValueError, TypeError, IndexError):
        pass
    return False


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
                async with net.client(timeout=httpx.Timeout(600, connect=10)) as c:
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
    async with net.client(timeout=httpx.Timeout(10, connect=3)) as c:
        for h in hosts:
            try:
                r = await c.get(f"{h.url}/system_stats")
            except httpx.HTTPError as e:
                out.append(f"{h.name} ({h.url}): not reachable ({type(e).__name__}). "
                           + ("Workforce has only just started and is still opening it: try again in a minute or two."
                              if h.url in pool.opening() else "Is ComfyUI running?"))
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
    async with net.client(timeout=httpx.Timeout(10, connect=3)) as c:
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


REFERENCE_WORKFLOWS = {"txt2img.json": "img2img.json", "krea2_turbo.json": "krea2_turbo_img2img.json"}


def _reference(root: Path, rel: str, out: Path) -> tuple[str, bytes]:
    if not isinstance(rel, str):
        raise ToolError("reference_image must be a workspace path.")
    path = safe_path(root, rel)
    if path == out:
        raise ToolError("Use a different output_path to keep the reference picture.")
    if not path.is_file() or path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
        raise ToolError("reference_image must be a workspace PNG, JPEG or WebP file.")
    limit = 20 * 1024 * 1024
    with path.open("rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ToolError("reference_image exceeds 20 MB.")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", data
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg", data
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp", data
    raise ToolError("The reference picture is not a PNG, JPEG or WebP image.")


async def _upload_reference(c, base, reference):
    kind, data = reference
    name = f"workforce-{uuid.uuid4().hex}.{kind}"
    r = await c.post(f"{base}/upload/image", files={"image": (name, data, f"image/{kind}")})
    if r.status_code != 200:
        raise ToolError(f"ComfyUI rejected the reference picture (HTTP {r.status_code}).")
    try:
        saved = r.json()
        if saved.get("name") == name and not saved.get("subfolder"):
            return name
    except (ValueError, AttributeError):
        pass
    raise ToolError("ComfyUI did not confirm the reference picture upload.")


@ctool("generate_image",
       "Generate an image with the local ComfyUI server and save it into the workspace. Write a detailed visual prompt.",
       {"prompt": S("Positive prompt describing the image."), "output_path": S("Where to save, e.g. 'art/hero.png'."),
        "negative_prompt": S("Things to avoid."), "width": I("Pixels. Default 1024."), "height": I("Pixels. Default 1024."),
        "steps": I("Sampler steps. Default 25."), "seed": I("Seed; random if omitted."),
        "reference_image": S("Workspace PNG, JPEG or WebP (up to 20 MB) to upload to the selected ComfyUI host. "
                             "Use a different output path. The built-in reference workflows crop to width and height."),
        "denoise": {"type": "number", "minimum": 0, "maximum": 1,
                    "description": "With reference_image: 0 keeps the picture close, 1 redraws it. Default 0.55."},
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
    ref = args.get("reference_image")
    selected = args.get("workflow") or cc["default_workflow"]
    if ref:
        selected = REFERENCE_WORKFLOWS.get(selected, selected)
    elif "denoise" in args:
        raise ToolError("denoise requires reference_image.")
    wf_path = Path(cc["workflows_dir"]) / selected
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
    template = wf_path.read_text(encoding="utf-8")
    reference = None
    if ref:
        if "{{reference_image}}" not in template or "{{denoise}}" not in template:
            raise ToolError(f"{wf_path.name} cannot use a reference picture. Choose img2img.json or krea2_turbo_img2img.json.")
        amount = args.get("denoise", 0.55)
        if type(amount) not in (float, int) or not 0 <= amount <= 1:
            raise ToolError("denoise must be a number from 0 to 1.")
        values["denoise"] = amount
        reference = await asyncio.to_thread(_reference, rt.org.root, ref, out)
    elif "{{reference_image}}" in template:
        raise ToolError(f"{wf_path.name} requires reference_image.")
    workflow = render_workflow(template, values)
    loaders = [node["inputs"] for node in workflow.values() if node.get("class_type") == "LoadImage"
               and node.get("inputs", {}).get("image") == "{{reference_image}}"]
    if reference and not loaders:
        raise ToolError("This workflow needs a LoadImage node with {{reference_image}}.")

    async def prepare(c, base):
        if reference:
            uploaded = await _upload_reference(c, base, reference)
            for loader in loaders:
                loader["image"] = uploaded

    async def save(c, base, entry):
        images = [img for node in entry.get("outputs", {}).values() for img in node.get("images", [])]
        if not images:
            raise ToolError("ComfyUI finished but produced no images. Check the workflow's SaveImage node.")
        saved = []
        for i, img in enumerate(images):
            v = await c.get(f"{base}/view", params={"filename": img["filename"], "subfolder": img.get("subfolder", ""),
                                                    "type": img.get("type", "output")})
            v.raise_for_status()
            target = out if i == 0 else out.with_name(f"{out.stem}_{i}{out.suffix or '.png'}")
            if reference and target.resolve() == safe_path(rt.org.root, ref):
                raise ToolError("An additional output would overwrite the reference. Change output_path.")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(v.content)
            record_from_tool(rt, target)
            saved.append(target.relative_to(rt.org.root).as_posix())
        return saved
    ready = await _comfy_ready(rt)
    ready, loras = await check_image_args(ready, args)
    set_sampler(workflow, values.get("sampler"), values.get("scheduler"), values.get("cfg"))
    if loras:
        add_loras(workflow, loras)
    saved = await _render(rt, ready, workflow, args["output_path"], "This picture", int(cc["timeout_s"]), prepare, save)
    return f"Saved {len(saved)} image(s): {', '.join(saved)} (seed {values['seed']})."


async def _comfy_ready(rt) -> list:
    """The ComfyUI machines that work right now. Raises a ToolError when none does."""
    cc = rt.cfg["comfyui"]
    pool = rt.org.compute
    # Fail in seconds, before the GPU is cleared for this job, when ComfyUI is down or broken.
    ready, why = await pool.comfyui_ready(cc.get("host"))
    wait_s = float(rt.org.cfg["limits"].get("local_outage_wait_s", 120) or 0)
    if (not ready and wait_s and "needs a restart" not in (why or "")
            and await pool.wait_until_up("comfyui", wait_s, rt.note_wait, pin=cc.get("host"))):
        ready, why = await pool.comfyui_ready(cc.get("host"))   # it came back (or was started): check it properly
    if not ready:
        raise ToolError(why or "No ComfyUI machine is reachable.")
    return ready


async def _render(rt, ready: list, workflow: dict, what: str, it: str, limit: int, prepare, save) -> list[str]:
    """Run a workflow on ComfyUI when it's this one's turn on the card, and save what it made. limit: seconds of rendering.
    prepare(client, base) uploads what the workflow reads; save(client, base, entry) keeps the results."""
    cc, pool = rt.cfg["comfyui"], rt.org.compute
    not_ready = {h.name for h in pool.candidates("comfyui", pin=cc.get("host"))} - {h.name for h in ready}
    try:
        async with pool.use("comfyui", pin=cc.get("host"), on_wait=rt.note_wait, exclude=not_ready, who=_who(rt),
                            tell=getattr(rt, "card_note", None)) as host:
            base = host.url
            prompt_id, done = "", False
            rt.queued = False
            rt.note_activity(f"Rendering on {host.name}")
            try:
                async with net.client(timeout=30) as c:
                    await prepare(c, base)
                    r = await c.post(f"{base}/prompt", json={"prompt": workflow, "client_id": getattr(pool, "client_id", uuid.uuid4().hex)})
                    if r.status_code >= 500:
                        pool.mark_down(host, comfyui_restart_msg(host, r.status_code))
                        raise ToolError(comfyui_restart_msg(host, r.status_code))
                    if r.status_code != 200:
                        raise ToolError(f"ComfyUI rejected the workflow: {r.text[:800]}")
                    prompt_id = r.json()["prompt_id"]
                    pool.note_our_prompt(prompt_id)     # so it isn't taken for an image job outside Workforce
                    rt.note_activity(f"ComfyUI rendering {what}")
                    longest = int(cc.get("queue_timeout_s", 7200))
                    asked = began = time.monotonic()        # began: when it started to render, as far as we know
                    look, in_line = 0.0, False
                    entry = None
                    errors = 0
                    while True:
                        now = time.monotonic()
                        if now >= look:                     # the time limit is for rendering, not for other people's pictures
                            look = now + LOOK_S
                            place = await _place(c, base, prompt_id)
                            in_line = in_line if place is None and rt.queued else bool(place) and not place[0]
                            if in_line:
                                began = now
                                n = place[1] if place else 0
                                rt.note_wait("Waiting in ComfyUI's queue" + (f": {n} job{'s' if n > 1 else ''} before " if n else " with ")
                                             + what)
                            elif rt.queued:
                                rt.queued = False
                                rt.note_activity(f"ComfyUI rendering {what}")
                        if now - (asked if in_line else began) >= (longest if in_line else limit):
                            break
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
                        gone = await asyncio.shield(_take_back(base, prompt_id))
                        done = gone                 # else it's tried once more on the way out
                        how = (f"waited {longest // 60} minutes in ComfyUI's queue" if in_line else
                               f"wasn't finished after {limit} seconds of rendering")
                        raise ToolError(f"{it} {how}" + (", so it was taken out." if gone else
                                        ". ComfyUI didn't confirm that it stopped: look at its queue before you try again.") +
                                        ("" if in_line else " The graphics card may be busy or short of memory: a smaller "
                                         "picture or fewer steps is quicker."))
                    done = True
                    status = entry.get("status", {})
                    if status.get("status_str") == "error":
                        raise ToolError(f"ComfyUI error: {json.dumps(status.get('messages', []))[:800]}")
                    saved = await save(c, base, entry)
            finally:
                if prompt_id and not done:              # stopped, timed out or lost: before the card goes to someone else
                    await asyncio.shield(_take_back(base, prompt_id))
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise ToolError(f"ComfyUI unreachable: {e}")
    except (httpx.HTTPError, RuntimeError) as e:
        raise ToolError(f"ComfyUI error: {e}")
    return saved


# ------------------------------------------------------------------ any workflow, not only the picture templates
WORKFLOW_MB = 500
FROM_WORKSPACE = "workspace:"
_OUTSIDE = re.compile(r"^\s*(?:[A-Za-z]:[\\/]|[\\/]|~[\\/]|(?:file|https?|ftp)://)|(?:^|[\\/])\.\.(?:[\\/]|\s*$)", re.I)
_BUILT_IN = re.compile(r"(?:nodes|comfy_extras)(?:\.|$)")      # what comes with ComfyUI and runs on this computer


def _inputs(workflow: dict):
    """Every text a workflow's nodes are given: (the list or dict that holds it, its place there, the text)."""
    todo = [n["inputs"] for n in workflow.values()]
    while todo:
        x = todo.pop()
        for k, v in list(x.items() if isinstance(x, dict) else enumerate(x)):
            if isinstance(v, str):
                yield x, k, v
            elif isinstance(v, (dict, list)):
                todo.append(v)


async def _built_in_only(hosts: list, workflow: dict) -> list:
    """The machines whose own, built-in nodes can run it. An add-on's node may run any code, open any file or go online, and
    ComfyUI's cloud nodes cost money, so both are refused by where ComfyUI says a node comes from, not by its name."""
    kinds, ok, why = sorted({n["class_type"] for n in workflow.values()}), [], []
    async with net.client(timeout=httpx.Timeout(20, connect=3)) as c:
        for h in hosts:
            bad = []
            for kind in kinds:
                try:
                    r = await c.get(f"{h.url}/object_info/{quote(kind, safe='')}")
                    info = r.json().get(kind) if r.status_code == 200 else None
                except (httpx.HTTPError, ValueError, AttributeError):
                    info = None
                if not isinstance(info, dict):
                    bad.append(f"{kind} isn't installed")
                elif info.get("api_node") or not _BUILT_IN.match(str(info.get("python_module") or "")):
                    bad.append(f"{kind} is a paid cloud node" if info.get("api_node") else f"{kind} comes from an add-on")
            if bad:
                why += bad
            else:
                ok.append(h)
    if not ok:
        raise ToolError("Only nodes that come with ComfyUI and run on this computer are allowed here: "
                        + "; ".join(list(dict.fromkeys(why))[:8]) + ". Use built-in nodes instead.")
    return ok


def _free_name(folder: Path, name: str) -> Path:
    """An empty new file that is ours from now on: the first free name, also when others are saving here."""
    folder.mkdir(parents=True, exist_ok=True)
    stem, end, n = Path(name).stem, Path(name).suffix, 1
    while True:
        target = folder / (name if n == 1 else f"{stem}-{n}{end}")
        try:
            target.open("xb").close()
            return target
        except FileExistsError:
            n += 1


@ctool("run_workflow",
       "Run any ComfyUI workflow you saved in the workspace (API format, as POST /prompt takes it), wait for it, and save every "
       "picture, video or sound it makes. For work generate_image can't do: another model, video, enlarging, talking faces. "
       "Workforce waits for your turn on the graphics card. Files it reads: write \"workspace:art/face.png\" as the node's input "
       "and Workforce uploads that file. Only nodes that come with ComfyUI. Model names: list_image_models.",
       {"workflow_path": S("The workflow's JSON file in the workspace."),
        "output_folder": S("Workspace folder for the results. Existing files are kept: a new one gets a number."),
        "minutes": I("How long it may render, 1 to 60. Default 15. Waiting for its turn doesn't count.")},
       ["workflow_path", "output_folder"])
async def run_workflow(rt, args):
    root = rt.org.root
    path = safe_path(root, args["workflow_path"])
    minutes = args.get("minutes", 15)
    if type(minutes) is not int or not 1 <= minutes <= 60:
        raise ToolError("minutes must be 1 to 60.")
    if not path.is_file():
        raise ToolError(f"{args['workflow_path']} doesn't exist.")
    refuse_boss_answers(rt, args["output_folder"])
    folder = safe_path(root, args["output_folder"])
    try:
        workflow = json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError) as e:
        raise ToolError(f"{args['workflow_path']} isn't readable JSON: {e}")
    if isinstance(workflow, dict) and isinstance(workflow.get("prompt"), dict):
        workflow = workflow["prompt"]
    if not isinstance(workflow, dict) or not workflow or not all(
            isinstance(n, dict) and isinstance(n.get("class_type"), str) and isinstance(n.get("inputs"), dict) for n in workflow.values()):
        raise ToolError("That isn't an API-format workflow: {\"1\": {\"class_type\": ..., \"inputs\": {...}}, ...}. In ComfyUI, use "
                        "Export (API), not Save.")
    uploads: dict[str, list] = {}
    for holder, key, text in _inputs(workflow):
        if text.startswith(FROM_WORKSPACE):
            uploads.setdefault(text[len(FROM_WORKSPACE):].strip(), []).append((holder, key))
        elif _OUTSIDE.search(text):
            raise ToolError(f"This input points outside the workspace: {text[:120]!r}. Put the file in the workspace and write "
                            "\"workspace:folder/file\" instead; name models as list_image_models shows them.")
    files = {}
    for rel in uploads:
        f = safe_path(root, rel)
        if not f.is_file():
            raise ToolError(f"{rel} doesn't exist in the workspace.")
        if f.stat().st_size > WORKFLOW_MB * 1024 * 1024:
            raise ToolError(f"{rel} is over {WORKFLOW_MB} MB.")
        files[rel] = f

    async def prepare(c, base):
        for rel, f in files.items():
            name = f"workforce-{uuid.uuid4().hex}{f.suffix.lower()}"
            with f.open("rb") as data:
                r = await c.post(f"{base}/upload/image", files={"image": (name, data)}, timeout=300)
            if r.status_code != 200 or r.json().get("name") != name:
                raise ToolError(f"ComfyUI didn't take {rel} (HTTP {r.status_code}).")
            for holder, key in uploads[rel]:
                holder[key] = name

    async def save(c, base, entry):
        made = [x for node in entry.get("outputs", {}).values() if isinstance(node, dict) for group in node.values()
                if isinstance(group, list) for x in group if isinstance(x, dict) and x.get("filename")]
        made = [x for x in made if x.get("type", "output") == "output"] or made       # previews only when there's nothing else
        if not made:
            raise ToolError("ComfyUI finished but saved no files. Check that the workflow ends in a node that saves its result.")
        saved = []
        for x in made:
            name = Path(str(x["filename"]).replace("\\", "/")).name
            safe_path(root, f"{args['output_folder']}/{name}")
            target, part, kept = _free_name(folder, name), None, False
            try:
                fd, made_as = tempfile.mkstemp(prefix=".saving-", dir=folder)
                os.close(fd)
                part = Path(made_as)
                async with c.stream("GET", f"{base}/view", params={k: x.get(k, d) for k, d in
                                    (("filename", ""), ("subfolder", ""), ("type", "output"))}, timeout=300) as v:
                    v.raise_for_status()
                    with part.open("wb") as out:
                        async for chunk in v.aiter_bytes(1 << 20):
                            out.write(chunk)
                            rt.touch()
                part.replace(target)
                kept = True
            finally:
                if part:
                    part.unlink(missing_ok=True)
                if not kept:
                    target.unlink(missing_ok=True)
            record_from_tool(rt, target)
            saved.append(target.relative_to(root.resolve()).as_posix())
        return saved
    ready = await _built_in_only(await _comfy_ready(rt), workflow)
    saved = await _render(rt, ready, workflow, args["workflow_path"], "This workflow", minutes * 60, prepare, save)
    return f"Saved {len(saved)} file(s): {', '.join(saved)}"
