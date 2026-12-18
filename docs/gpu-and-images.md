# GPUs and images

Running local models and image generation on one or more graphics cards.

- [Adding a second GPU machine](#adding-a-second-gpu-machine-eg-an-rtx-2070-super)
- [Ollama and ComfyUI on one graphics card](#ollama-and-comfyui-on-one-graphics-card)
- [Images: models, LoRAs and samplers](#images-models-loras-and-samplers)

To install Ollama, ComfyUI models or local agents, see [Installing and running](installing.md).

## Adding a second GPU machine (e.g. an RTX 2070 Super)

An RTX 2070 Super has 8 GB of VRAM:
- **Ollama:** 7–8B models at Q4 quantization, such as `qwen2.5-coder:7b`, `llama3.1:8b` or `qwen3:8b`.
- **ComfyUI:** SD 1.5 runs fast. SDXL works; try `--lowvram` if you hit out-of-memory errors.

Keep larger models on your main machine.

1. On the box, make Ollama listen on the network:

   ```bash
   OLLAMA_HOST=0.0.0.0 ollama serve
   ```

   Then pull the models you want:

   ```bash
   ollama pull qwen2.5-coder:7b
   ```

2. Start ComfyUI listening on the network (from its install folder):

   ```bash
   python main.py --listen 0.0.0.0
   ```

3. Open ports 11434 and 8188 to your LAN only. Neither service has authentication.
4. In `config.yaml`, list both machines:

   ```yaml
   ollama:
     hosts:
       - {name: main,    url: http://localhost:11434,    max_concurrent: 1}
       - {name: gpu-box, url: http://192.168.1.50:11434, max_concurrent: 1}
   comfyui:
     hosts:
       - {name: gpu-box, url: http://192.168.1.50:8188, max_concurrent: 1}
   ```

How requests are routed:
- Each request goes to a machine that has the model, preferring the least busy one.
- When every slot is full, agents queue. They show "Waiting for a free GPU", which doesn't count as stuck.
- An unreachable machine is marked down and the request fails over to another machine. Machines are health-checked every 20 seconds, and the dashboard header shows their status.
- To pin a tier to one machine, set `host: gpu-box` on it. For ComfyUI, set `comfyui.host`.

OpenClaw and Hermes use their own model settings. Point their Ollama provider at the box, `http://192.168.1.50:11434`, so they use its GPU too.

## Ollama and ComfyUI on one graphics card

Ollama and ComfyUI each try to fill the graphics card. On one card (for example a 16 GB RX 9070 XT), an image model
such as Krea 2 (about 12.5 GB plus its 5 GB text model) and a 12B Ollama model (about 11.5 GB) don't fit together, and
ComfyUI crashes. Workforce makes them take turns:

1. When an Ollama and a ComfyUI run on the same machine, they share one GPU lease. Local-model work (Ollama requests,
   OpenClaw and Hermes runs) or image jobs hold it, never both.
2. Before an image job, Workforce waits for running model requests to finish, holds new ones back, and unloads Ollama's
   models from the card. Ollama loads them again on the next request. Unloading also ends Ollama's model process, which
   frees its system RAM as well (about 12 GB for a 12B model, even with the model fully on the GPU). That leaves room
   for Windows to keep ComfyUI's model files cached, so a big image model isn't read from disk again for every job.
3. Before model work resumes, Workforce asks ComfyUI to free its memory. If that fails, the work runs anyway.
4. An OpenClaw or Hermes run holds the model side for its whole run. Image jobs wait for it, and it waits for a running
   image job.
5. Once an image job is waiting, new model requests queue behind it, so queued image jobs run back to back and the
   image model loads once per batch, not once per image. After 3 images in a row (or 5 minutes of images), waiting
   model work goes first. Raise `max_image_batch` if you'd rather have longer image batches.

Waiting agents show it on their card, for example "Waiting for the GPU: an image job is running". This doesn't count as
stuck. The dashboard header shows who holds each shared card and what's waiting, for example
"GPU local · image job: Iris (2 image jobs waiting)". The same is in `/api/state` under `compute[].gpu_lease`.

**System RAM.** Recent ComfyUI versions pin a model's weights in RAM after use, so a model like Krea 2 holds about
16 GB that Windows can't page out, and Ollama and everything else get pushed into the page file. Start ComfyUI with
`--disable-pinned-memory`. The weights then sit in Windows' file cache instead, which is given up when RAM is needed
and still makes the next load fast. Setup's **Start ComfyUI** button adds this flag when your ComfyUI version has it.
ComfyUI Desktop starts ComfyUI with its own settings; add the flag there under *Server config* if it offers one.

If ComfyUI is down, or answers with HTTP 500 (it does after a GPU driver crash, until restarted), image jobs fail in
seconds with "ComfyUI needs a restart" instead of waiting for the timeout. Models aren't unloaded for a job that can't run.

Settings in `config.yaml` (defaults shown):

```yaml
gpu:
  share: auto              # off: never take turns
  max_image_batch: 3       # images in a row before waiting model work goes first
  image_batch_s: 300       # or this many seconds of images
  unload_ollama: true      # unload Ollama's models before an image job
  free_comfyui: true       # ask ComfyUI to free its memory before model work resumes
  yield_to_outside_jobs: true   # image jobs Workforce didn't start hold the card too (see below)
  model_switch_after_s: 120     # longest a request waits for Ollama to switch to its model
  reload_alert_per_hour: 10     # more model loads than this in an hour: one line in the feed
  watch_s: 5                    # how often the shared card is looked at (0 = never)
```

Hosts are on the same card when they're on the same machine (`localhost`, `127.0.0.1` and `0.0.0.0` all count as this
computer). For machines with several cards, or two addresses for one machine, set the same `gpu_group` on the hosts that
share a card:

```yaml
ollama:
  hosts:
    - {name: main, url: http://localhost:11434, gpu_group: rx9070}
comfyui:
  hosts:
    - {name: main, url: http://127.0.0.1:8188, gpu_group: rx9070}
```

OpenClaw and Hermes take turns on this computer's card (the one under a local Ollama).

### Image jobs Workforce didn't start

You may run your own scripts or ComfyUI's own page against the same ComfyUI. Workforce doesn't start those jobs, but
they fill the card just the same. If Ollama keeps a model loaded meanwhile, Windows moves Ollama's GPU buffers into
shared system RAM: it gets slow (over PCIe) and free RAM drops to nothing. So every 5 seconds Workforce reads each
shared ComfyUI's queue (`GET /queue`), and a running or waiting prompt that Workforce didn't submit holds the card:

1. New model requests and OpenClaw/Hermes runs wait. Agents show "Waiting for the GPU: an image job outside Workforce
   is running (ComfyUI queue: 1 running, 3 waiting)". That's infrastructure, so it doesn't count as stuck.
2. Once model requests already running finish, Ollama's models are unloaded (`keep_alive: 0`).
3. When ComfyUI's queue is empty, ComfyUI is asked to free its memory and model work goes again.

The dashboard's GPU chip shows it too: "GPU local · image job outside Workforce (ComfyUI queue: 1 running, 3 waiting)".
Workforce only reads the queue: it never cancels, reorders or changes those jobs. Workforce recognizes its own jobs by
its ComfyUI client id and prompt ids. To turn this off, set `gpu.yield_to_outside_jobs: false`.

### One model at a time

Ollama on a 16 GB card holds one model at a time. Two tiers on different models (say `gemma4:12b` with a 16K context
for the local tiers and `mimo-v2.6-ctx64k:9b` with 64K for Hermes) make it swap, and each swap reads 5–7 GB from disk.
A model with a different context size counts as a different model, because Ollama reloads it.

So on a shared card, requests are grouped by model and context size. While one model is loaded, its waiting requests go
first. Workforce switches to another model only when the loaded one has no work running or waiting, or once the other
has waited `gpu.model_switch_after_s` (120 s). An OpenClaw or Hermes run counts for its tier's `model`; set `model:` on
the `hermes` tier so it is grouped too.

Workforce also counts how often Ollama loads a model (from `GET /api/ps`). The count for the last hour is in
`/api/state` (`compute[].gpu_lease.reloads_last_hour`, next to `loaded_model` and `outside`). Past
`gpu.reload_alert_per_hour` (10), the feed gets one line an hour naming the two models, for example "Ollama loaded models
23 times in the last hour on GPU local, mostly gemma4:12b and mimo-v2.6-ctx64k:9b". The fix is to put those tiers on one
model and one context size.

## Images: models, LoRAs and samplers

`list_image_models` shows what each ComfyUI machine has: LoRAs, diffusion models, checkpoints, text encoders, VAEs,
samplers and schedulers. It only reads. Agents are told to check it before planning art that needs a particular LoRA or
model. Agents never download LoRAs or models themselves, and there's no download tool for them. When one they need
isn't installed, they ask their boss once, naming the exact file, where it comes from and its size. They suggest only a
LoRA they'll actually use, so your disk doesn't fill with unused ones, and when unsure they try without it first.

`generate_image` takes these optional settings on top of the prompt, size, steps and seed:
- `sampler`, `scheduler`, `cfg`: set on the workflow's sampler nodes (`KSampler`, `KSamplerAdvanced`, `KSamplerSelect`,
  `BasicScheduler`, `CFGGuider`). Left out, the workflow's own values are used.
- `loras`: a list of `{name, strength}`, strength 1.0 by default. Workforce adds the LoRA loaders to any workflow, right
  after the model loader: `LoraLoaderModelOnly` for a diffusion model (`UNETLoader`), or `LoraLoader` when the
  workflow's prompt takes its CLIP from a checkpoint. No separate template is needed per LoRA.
- A LoRA name can leave out its folder and extension (`coloring_book` finds `styles/coloring_book.safetensors`). A LoRA,
  sampler or scheduler that isn't installed is an error that lists the installed ones, before anything is rendered.

Workflow templates can give placeholders a default: `"{{sampler|er_sde}}"` uses `er_sde` when no sampler is given, and
`"{{cfg|1.0}}"` becomes the number 1.0. The built-in `txt2img.json` and `krea2_turbo.json` use this, and templates
without defaults work as before.
