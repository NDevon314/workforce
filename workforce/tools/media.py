"""Ollama (local LLM) and ComfyUI (image generation) tools."""
from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from pathlib import Path

import httpx

from ..compute import comfyui_restart_msg
from .base import I, S, ToolError, make_registry, safe_path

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
    payload = {"model": model, "prompt": args["prompt"], "stream": False, "options": {"num_ctx": oc.get("num_ctx", 16384)}}
    if args.get("system"):
        payload["system"] = args["system"]
    try:
        async with rt.org.compute.use("ollama", model, on_wait=rt.note_wait, who=_who(rt)) as host:
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10)) as c:
                    r = await c.post(f"{host.url}/api/generate", json=payload)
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
    return "\n".join(f"{h.name} ({h.url}): {', '.join(h.models) or 'no models'}" for h in hosts if h.up)


def render_workflow(template_text: str, values: dict) -> dict:
    """Fill {{placeholders}} in an API-format ComfyUI workflow. Numbers replace "{{x}}" including quotes."""
    text = template_text
    for k, v in values.items():
        if isinstance(v, (int, float)):
            text = text.replace(f'"{{{{{k}}}}}"', str(v))
        text = text.replace(f"{{{{{k}}}}}", json.dumps(str(v))[1:-1])
    return json.loads(text)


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
        "workflow": S("Workflow template file name from list_workflows. Default: the configured default.")},
       ["prompt", "output_path"])
async def generate_image(rt, args):
    cc = rt.cfg["comfyui"]
    wf_path = Path(cc["workflows_dir"]) / (args.get("workflow") or cc["default_workflow"])
    if not wf_path.is_file():
        raise ToolError(f"Workflow {wf_path.name} not found. Use list_workflows.")
    out = safe_path(rt.org.root, args["output_path"])
    values = {
        "prompt": args["prompt"], "negative": args.get("negative_prompt", "blurry, low quality, watermark, text"),
        "width": int(args.get("width", 1024)), "height": int(args.get("height", 1024)),
        "steps": int(args.get("steps", 25)), "seed": int(args.get("seed", random.randint(1, 2**31 - 1))),
        "checkpoint": cc["checkpoint"],
    }
    workflow = render_workflow(wf_path.read_text(encoding="utf-8"), values)
    pool = rt.org.compute
    # Fail in seconds, before the GPU is cleared for this job, when ComfyUI is down or broken.
    ready, why = await pool.comfyui_ready(cc.get("host"))
    if not ready:
        raise ToolError(why or "No ComfyUI machine is reachable.")
    not_ready = {h.name for h in pool.candidates("comfyui", pin=cc.get("host"))} - {h.name for h in ready}
    try:
        async with pool.use("comfyui", pin=cc.get("host"), on_wait=rt.note_wait, exclude=not_ready, who=_who(rt)) as host:
            base = host.url
            rt.note_activity(f"Rendering on {host.name}")
            async with httpx.AsyncClient(timeout=30) as c:
                r = await c.post(f"{base}/prompt", json={"prompt": workflow, "client_id": uuid.uuid4().hex})
                if r.status_code >= 500:
                    pool.mark_down(host, comfyui_restart_msg(host, r.status_code))
                    raise ToolError(comfyui_restart_msg(host, r.status_code))
                if r.status_code != 200:
                    raise ToolError(f"ComfyUI rejected the workflow: {r.text[:800]}")
                prompt_id = r.json()["prompt_id"]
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
                    saved.append(target.relative_to(rt.org.root).as_posix())
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise ToolError(f"ComfyUI unreachable: {e}")
    except (httpx.HTTPError, RuntimeError) as e:
        raise ToolError(f"ComfyUI error: {e}")
    return f"Saved {len(saved)} image(s): {', '.join(saved)} (seed {values['seed']})."
