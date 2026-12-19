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
  host_check_s: 60              # Windows: how often to check Ollama's model is really in VRAM (0 = never)
  reload_from_system_ram: true  # unload it once while the GPU is idle when it's mostly in system RAM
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
has waited `gpu.model_switch_after_s` (120 s). An OpenClaw or Hermes run counts for its tier's `model`. When the
`hermes` tier names none, Workforce reads the model from Hermes' own settings, if Hermes uses an Ollama on this computer
that Workforce knows. That model only counts next to one that's known not to fit on the card with it.

**A leader and a Hermes run on different models.** A run holds the card for its whole length, and Ollama may load the
leader's model next to the run's, even when the two don't fit: it can misjudge how much of the card is free. Measured
on a 16 GB card with ROCm, where `gemma4:12b` needs about 9 GB and `mimo-v2.6-ctx64k:9b` with 64K about 7 GB:

| On the card | Output tokens/s |
|---|---|
| gemma4:12b alone | 40 to 65 |
| mimo-v2.6-ctx64k:9b alone, or just after gemma began loading next to it | 40 to 50 |
| both loaded, both answering | 10 to 16 each |
| both loaded, only gemma answering | 15 to 20 |

Having both in memory is what makes it slow, not only both answering at once. So when the two don't fit, they take turns:

1. A leader's request waits while the run has the card, at most `gpu.model_switch_after_s`. It doesn't wait for the
   whole run, which can take an hour.
2. Then Workforce has Ollama unload the run's model once its current answer is done (it's never cut off), and the
   leader's turn begins. If that answer takes over 10 minutes more, the request runs next to it after all.
3. For the next `gpu.model_switch_after_s` the leader's other requests go at once. After that the leader's model is
   unloaded, once, and the run has the card to itself until a leader has waited again.

**The two still overlap during a leader's turn.** Hermes talks to Ollama directly, so Workforce can't hold its requests
back: after its next tool call it asks its model again, and Ollama loads that model after the leader's current answer or
next to it. The first answer of a turn often runs alone; the later ones mostly run next to the run's model, both slow.
So turns keep the run fast between a leader's turns, and the leader pays for it. In a simulation of a leader with 20
short requests during a run, with the speeds above, the run took 33 minutes instead of 80 and the leader 24 instead of
11. One request in four waited 2 to 3 minutes, the others not at all. To avoid both the waits and the overlap,
put both on one model with one context size.

Workforce estimates whether two models fit from their size on disk, their context and the card's memory, with 2 GB to
spare. The card's memory is what ComfyUI last reported, or what the graphics driver says when ComfyUI hasn't run yet. When
the two fit, or when a size isn't known, there are no turns for Hermes' own model: nobody waits and nothing is unloaded.
Workforce only unloads the run's model and the one whose turn is over, never a model that another program loaded. All this
needs a card that Ollama and ComfyUI share.

Workforce also counts how often Ollama loads a model (from `GET /api/ps`). The count for the last hour is in
`/api/state` (`compute[].gpu_lease.reloads_last_hour`, next to `loaded_model` and `outside`). Past
`gpu.reload_alert_per_hour` (10), the feed gets one line an hour naming the two models, for example "Ollama loaded models
23 times in the last hour on GPU local, mostly gemma4:12b and mimo-v2.6-ctx64k:9b". The fix is to put those tiers on one
model and one context size.

### Slow or stuck: what a Hermes run is doing

Hermes prints nothing until it's done, and one answer of a local model can take many minutes. So Workforce looks every
5 seconds at Hermes' own log (`logs/agent.log` in its home folder) and at Ollama, and the staff card says what it sees:

- "Step 7: working, 5 min so far, about 13 tokens a second. Slow, not stuck. Last tool: terminal."
- "Step 7: waiting for its turn on the GPU, 2 min since the last step."
- "Step 7: no sign of life for 6 min. Workforce ends the run at 15 min."
- "Step 7: nothing new in Hermes' log for 6 min. Its model is loaded, but that may be for someone else, so Workforce can't
  tell if it's slow or stuck."

Each finished step counts on the card and gets a line in the staff member's activity log. Only step numbers, times,
token counts and tool names are read from Hermes' log, never what was asked or answered.

"Slow, not stuck" means Ollama is answering with the run's model now. Ollama only shows that for an answer that has gone
on longer than its keep-alive (5 minutes unless you changed it), and never for the first answer after it loads the model.
Otherwise, or while someone else uses the same model, the model is just loaded, and the card says Workforce can't tell. It
doesn't end such a run. After the tier's
`stuck_after_s` (900 s) without a new line in the log, its leader is told, as for any staff member who goes quiet.

Workforce ends a run only when it can know that nothing is happening: Hermes' settings point at an Ollama on this computer
that Workforce knows, and for `stuck_after_s` there was no new line in the log and the model wasn't loaded or waiting for
the card. The task fails with the reason, so its leader can send it out again. If Ollama isn't reachable, the task is
blocked and retried instead. A long answer isn't ended while the model is answering, up to 6 times `stuck_after_s` (90
minutes) for one step. When Hermes' model runs somewhere else (Ollama on another computer, LM Studio, llama.cpp, a cloud
model), its run is never ended for being quiet; the usual stuck check tells its leader. Runs of other agents (OpenClaw, your own)
aren't ended; a long silence shows as slow while their local model is answering, and otherwise the usual stuck check
tells their leader.

**Stopping a run.** Hermes works in a background process (its gateway) that can outlive the `hermes` command. When a
task is taken away or a run is ended, Workforce asks Hermes to stop with `hermes gateway stop --interrupt`, for at most
45 seconds, and then ends the command. It does that only when Hermes started that process by itself and nobody else is
using it. Otherwise, and when you fire someone or close Workforce, the command is ended at once, as before. Hermes then
notes "exited UNCLEANLY" and "unknown_execution" in its log. That doesn't hold up later runs: each one gets a new session.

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

### Model in system RAM

On Windows with Vulkan (an AMD card), Ollama's model can sit mostly in **shared system RAM** instead of VRAM, even
though Ollama's log says every layer is on the GPU ("offloaded 49/49 layers to GPU"). It still runs, but slower (over
PCIe), and it fills RAM. Ollama's own `size_vram` (in `ollama ps` and `/api/ps`) doesn't show this. Windows' per-process
GPU memory counters do: Task Manager's Details tab, columns "Dedicated GPU memory" and "Shared GPU memory", for
`llama-server.exe`.

Workforce reads those counters every `gpu.host_check_s` (60 s) on Windows, for an Ollama on this computer:
1. When Ollama's model is loaded and more than half of it (at least 1.5 GB) is in shared memory, the GPU chip says so,
   for example "Ollama's model is mostly in system RAM (3.3 GB VRAM, 6.4 GB shared)". `/api/state` has
   `ollama_gpu_memory_gb` and `ollama_in_system_ram` under `compute[].gpu_lease`. The feed gets one line.
2. Once the GPU is idle (no model requests, image jobs or outside ComfyUI jobs), Workforce unloads the model once, so the
   next request loads it again, into VRAM if the driver places it there.
3. If it's still in shared memory after that reload, the feed says reloading doesn't fix it on this computer, and
   Workforce doesn't try again until it sees a good load. Turn the reload off with `gpu.reload_from_system_ram: false`.

What we found on the RX 9070 XT (Ollama 0.40.23, Vulkan, AMD driver 32.0.32029.2010, 18 December 2026). We
tested on a separate `llama-server` on another port, with Ollama's own binary, model files and flags, while Workforce
had the GPU reserved and Ollama's model unloaded:

| Setup | VRAM / shared memory | Prompt tokens/s | Output tokens/s |
|---|---|---|---|
| Vulkan, as Ollama runs it, after ComfyUI has run a job | 3.4 / 6.5 GB | 480 to 620 | 19 |
| Vulkan, without the draft model | 2.8 / 6.4 GB | 600 | 8 |
| Vulkan with `--no-host` | 3.4 / 6.5 GB | 590 | 19 |
| Vulkan with `LLAMA_ARG_CACHE_RAM` 2048 or the default 8192 | 3.4 / 6.5 GB | 480 to 620 | 19 |
| **ROCm** (Ollama's `rocm_v7_1` runner) | **8.3 / 2.0 GB** | **990** | **35** |
| ROCm, without the draft model | 8.1 / 1.4 GB | 720 | 31 |

- The trigger is ComfyUI having run a job. A fresh Ollama that loaded right after ComfyUI started (no job yet) was
  fully in VRAM (9.8 / 0.6 GB) and gave 107 to 131 output tokens/s on real requests. Every Vulkan load after ComfyUI's
  first image job split again, even with about 7 GB of VRAM free. After its `/free`, ComfyUI's process still holds
  about 2.8 GB of VRAM in the AMD GPU runtime (outside PyTorch, so ComfyUI's `/system_stats` doesn't show it).
- So unloading and reloading the model doesn't help while ComfyUI is running.
- The prompt cache size, `--no-host` and the draft model don't change where the memory goes.
- ROCm keeps the model in VRAM with ComfyUI running: about twice as fast as the split Vulkan load and about 5 GB less
  system RAM. It's slower than Vulkan fully in VRAM, which only happens before ComfyUI's first job.
- Why Ollama uses Vulkan here: with the user environment variable `HIP_VISIBLE_DEVICES=1`, Ollama's ROCm check looks
  at the integrated GPU (gfx1036, unsupported) instead of the 9070 XT (gfx1201) and drops ROCm ("dropping ROCm
  device — no rocblas support for gfx target"). Without that variable, ROCm lists the iGPU as device 0 and the 9070 XT
  as device 1.

The fix: run Ollama on ROCm. For Ollama only (ComfyUI may need `HIP_VISIBLE_DEVICES=1` to pick the 9070 XT), start
Ollama without `HIP_VISIBLE_DEVICES` and with `OLLAMA_VULKAN=0`. In `config.yaml`:

```yaml
ollama:
  env: {HIP_VISIBLE_DEVICES: "", OLLAMA_VULKAN: "0"}   # a blank value removes the variable
```

This only applies when Workforce starts Ollama. If Ollama starts with Windows, it's already running by then, without
these settings: turn off its startup entry (Task Manager, Startup apps) so Workforce starts it.

Then check `llama-server.exe` in Task Manager: dedicated GPU memory about 8 GB, shared under 2 GB. Measured in Ollama
itself with gemma4:12b, after ComfyUI had run jobs (the same three requests before and after; restarting Ollama also
updated it from 0.40.23 to 0.40.24):

| Ollama on | VRAM / shared memory | llama-server private memory | Prompt tokens/s | Output tokens/s |
|---|---|---|---|---|
| Vulkan | 5.2 / 4.5 GB | 12.8 GB | 730 to 770 | 27 to 29 |
| ROCm | 7.7 to 8.2 / 1.3 to 1.8 GB | 10.4 GB | 690 to 1,950 | 37 to 42 |

Don't set `GGML_VK_PREFER_HOST_MEMORY`: it asks for host memory on purpose.
