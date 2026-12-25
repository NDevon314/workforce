# GPUs and images

Running local models and image generation on your graphics card. Most people have one card and need to change nothing.

- [Ollama and ComfyUI on one graphics card](#ollama-and-comfyui-on-one-graphics-card)
- [Images: models, LoRAs and samplers](#images-models-loras-and-samplers)
- [Adding a second GPU machine](#adding-a-second-gpu-machine)
- [Troubleshooting](#troubleshooting)

To install Ollama, models or local agents, see [Installing and running](installing.md).

## Ollama and ComfyUI on one graphics card

Ollama (text) and ComfyUI (images) each try to fill the card, and can crash it if they run together. Workforce makes them take turns:

- Before an image job, it waits for text work to finish and removes Ollama's models from the card.
- Before text work resumes, it asks ComfyUI to free its memory.
- Image jobs run in a batch: up to 3 images or 5 minutes, then waiting text work goes first.
- An OpenClaw or Hermes run keeps its turn until it finishes.

Waiting staff say so on their card ("Waiting for the GPU…"). That doesn't count as stuck. The dashboard shows who has the card.

**Your own image jobs** count too. If you use ComfyUI yourself while Workforce runs, its text work waits until your queue is empty. Workforce never cancels or changes your jobs.

### One model at a time

A typical card holds one Ollama model at a time, and each swap is slow. The same model with a different context size also counts as a swap. Workforce groups requests for the same model. If it warns that models are loading too often, put those roles on one model and one context size.

When Workforce starts Ollama on a single card, it sets `OLLAMA_MAX_LOADED_MODELS=1`, unless you've set it yourself. On Windows and Linux it also sets `OLLAMA_CONTEXT_LENGTH` to `ollama.num_ctx`, so scripts that call Ollama without a size share the model that's already loaded. A context length set in the Ollama app, in a model's own file or in the request comes first.

### Settings

Under `gpu:` in `config.yaml`, shown with their defaults:

```yaml
gpu:
  share: auto                  # off: never take turns
  max_image_batch: 3           # images in a row before waiting text work goes first
  image_batch_s: 300           # or this many seconds of images
  unload_ollama: true          # unload Ollama's models before an image job
  free_comfyui: true           # ask ComfyUI to free memory before text work resumes
  yield_to_outside_jobs: true  # wait for image jobs Workforce didn't start
  model_switch_after_s: 120    # how long a different model waits before it gets priority
  reload_alert_per_hour: 10    # warn past this many model loads in an hour
  watch_s: 5                   # how often to look at the card (0 = never)
  host_check_s: 30             # memory check, in seconds (30 at most, 0 = off)
  reload_from_system_ram: true # release idle models when memory is short
```

## Images: models, LoRAs and samplers

Staff check what ComfyUI has installed before planning art. They never download models or LoRAs themselves. If one is missing, they ask you, naming the file, its source and size.

For each image they can choose:

- `sampler`, `scheduler`, `cfg`: left out, the workflow's own values are used.
- `loras`: a list of `{name, strength}` (strength 1.0 by default). Workforce adds them to the workflow. The folder and extension can be left out of the name.

A name that isn't installed gives an error listing the ones that are.

Workflow files can set defaults for placeholders: `"{{sampler|er_sde}}"` or `"{{cfg|1.0}}"`.

## Adding a second GPU machine

Keep big models on your main computer. An 8 GB card suits 7–8B models and Stable Diffusion 1.5 (SDXL works; add `--lowvram` to ComfyUI if it runs out of memory).

1. On the second machine, let Ollama accept network connections, then download models:

   ```bash
   OLLAMA_HOST=0.0.0.0 ollama serve
   ollama pull qwen2.5-coder:7b
   ```

2. Start ComfyUI the same way, from its folder:

   ```bash
   python main.py --listen 0.0.0.0
   ```

3. Open ports 11434 and 8188 to your home network only. Neither has a password.
4. List both machines in `config.yaml`, using your second machine's address:

   ```yaml
   ollama:
     hosts:
       - {name: main,    url: http://localhost:11434,    max_concurrent: 1}
       - {name: gpu-box, url: http://192.168.1.50:11434, max_concurrent: 1}
   comfyui:
     hosts:
       - {name: main,    url: http://127.0.0.1:8188,     max_concurrent: 1}
       - {name: gpu-box, url: http://192.168.1.50:8188, max_concurrent: 1}
   ```

Requests go to the least busy machine that has the model. Workforce checks machines every 20 seconds and skips one that is down. To keep a role on one machine, add `host: gpu-box` to its tier; for images, set `comfyui.host`.

OpenClaw and Hermes have their own settings. Point their Ollama address at the second machine to use its card.

Machines are treated as separate cards. If two addresses share one card, give both hosts the same `gpu_group`:

```yaml
ollama:
  hosts:
    - {name: main, url: http://localhost:11434, gpu_group: card1}
comfyui:
  hosts:
    - {name: main, url: http://127.0.0.1:8188, gpu_group: card1}
```

## Troubleshooting

**"ComfyUI needs a restart".** ComfyUI is answering with an error, often after a graphics driver crash. Restart it.

**The computer runs out of memory.** ComfyUI can lock model files in RAM. Start it with `--disable-pinned-memory`. Workforce adds this when it starts ComfyUI, if your version supports it. In ComfyUI Desktop, look under *Server config*.

On Windows, when free RAM stays under 1.5 GB, Workforce holds back new model loads and image jobs until it's above 3 GB, and tells you. Allow about 2.5 GB for ComfyUI itself when judging what fits.

**A Hermes run is slow.** Hermes prints nothing until it finishes. Its staff card shows the step, time and last tool. Workforce ends a run only when it can tell nothing is happening, on a local Ollama (15 minutes of silence by default, `stuck_after_s`). A single answer may take up to 6 times that.

**Slow models on an AMD card (Windows).** After ComfyUI has made an image, Ollama with Vulkan may put much of its model in normal RAM. In Task Manager, **Details** tab, add the columns **Dedicated GPU memory** and **Shared GPU memory** and look at `llama-server.exe`. A large shared figure means this is happening.

The fix that worked on an RX 9070 XT is to run Ollama with ROCm:

```yaml
ollama:
  env: {HIP_VISIBLE_DEVICES: "", OLLAMA_VULKAN: "0"}   # a blank value removes the variable
```

This works only when Workforce starts Ollama, so turn off Ollama's own startup entry (Task Manager, **Startup apps**). ComfyUI may still need `HIP_VISIBLE_DEVICES=1`; this setting doesn't affect it. Don't set `GGML_VK_PREFER_HOST_MEMORY`.
