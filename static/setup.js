// Workforce setup page: API key, GPU machines, local agents, config editor.
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
async function call(method, url, body, signal) {
  const r = await fetch(url, { method, signal, headers: { "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || r.statusText);
  return d;
}
function msg(el, text, ok) { el.textContent = text; el.className = "msg " + (ok ? "ok" : "bad"); }

function hostRow(h, mock) {
  const state = mock && h.up == null ? "unk" : h.up ? "up" : h.up === false ? "down" : "unk";
  const label = state === "up" ? "online" : state === "down" ? "offline" : mock ? "demo" : "checking";
  const meta = h.kind === "ollama"
    ? (h.up ? (h.models.length ? h.models.join(", ") : "no models installed") : (h.error || ""))
    : (h.up ? [h.gpu, h.vram_free_gb != null ? h.vram_free_gb + " GB free" : ""].filter(Boolean).join(" · ") : (h.error || ""));
  return `<div class="host"><span class="dot ${state}"></span><b>${esc(h.name)}</b><span class="badge ${state === "up" ? "ok" : state === "down" ? "bad" : ""}">${label}</span>
    <span class="meta" title="${esc(h.url + " " + meta)}">${esc(h.url)}${meta ? " · " + esc(meta) : ""}</span></div>`;
}

async function loadStatus() {
  let s;
  const title = $("#setupState"), next = $("#setupNext"), retry = $("#checkSetup");
  retry.hidden = true;
  try {
    s = await call("GET", "/api/setup/status");
  } catch {
    title.textContent = "Could not check your setup";
    next.textContent = "Check that Workforce is running, then try again.";
    retry.hidden = false;
    return;
  }
  const local = s.ollama.some((host) => host.up && host.models?.length);
  const preferGpt = !s.local_only && s.gpt_primary;
  const cloud = !s.local_only && (s.has_api_key || s.claude_code_logged_in);
  title.textContent = s.mock ? "Demo mode" : preferGpt ? "GPT selected for cloud roles" : cloud ? "Claude access configured" :
    local ? "Local model detected" : "Check your model setup";
  next.textContent = s.mock ? "You can explore the dashboard with simulated staff. No API key is needed for the demo." :
    preferGpt ? "Check your ChatGPT sign-in and plan availability below." :
    cloud ? (s.has_api_key ? "A Claude API key is configured." : "Claude Code is signed in. You can skip the API key section.") :
    local ? "An Ollama machine is online with an installed model. Review assignments in Agents and models." :
    s.local_only ? "Local-only mode is on. Check your GPU machines and installed models." :
    "Open Agents and models to check your sign-in or install a local model.";
  $("#modeBadge").textContent = s.mock ? "demo mode" : s.local_only ? "local-only mode" : "live";
  $("#modeBadge").className = "badge " + (s.mock ? "warn" : s.local_only ? "warn" : "ok");
  const kb = $("#keyBadge");
  if (s.has_api_key) { kb.textContent = `set ${s.key_hint || ""} · from ${s.key_source || "environment"}`; kb.className = "badge ok"; }
  else if (s.claude_code_logged_in) { kb.textContent = `not needed · using your Claude ${s.claude_plan || ""} subscription via Claude Code`.replace("  ", " "); kb.className = "badge ok"; }
  else { kb.textContent = "optional"; kb.className = "badge"; }
  $("#secretsPath").textContent = s.secrets_path;
  $("#ollamaHosts").innerHTML = s.ollama.map((h) => hostRow(h, s.mock)).join("") || `<div class="hint">Ollama disabled in config.</div>`;
  $("#comfyHosts").innerHTML = s.comfyui.map((h) => hostRow(h, s.mock)).join("") || `<div class="hint">ComfyUI disabled in config.</div>`;
}

$("#checkSetup").onclick = loadStatus;

async function loadConfig() {
  const c = await call("GET", "/api/setup/config");
  $("#cfgText").value = c.text;
  $("#cfgPath").textContent = (c.exists ? "" : "new file: ") + c.path;
}

$("#keySave").onclick = async () => {
  const key = $("#keyInput").value.trim();
  if (!key) return;
  try {
    const r = await call("POST", "/api/setup/api_key", { key });
    if (r.ok) { $("#keyInput").value = ""; msg($("#keyMsg"), `Saved (${r.key_hint}). Staff can use Claude now.`, true); loadStatus(); }
    else msg($("#keyMsg"), r.error, false);
  } catch (e) { msg($("#keyMsg"), e.message, false); }
};
async function test(kind) {
  const url = $("#testUrl").value.trim(); if (!url) return;
  msg($("#testMsg"), "Testing…", true);
  try {
    const r = await call("POST", `/api/setup/test_${kind}`, { url });
    if (r.up) msg($("#testMsg"), kind === "ollama" ? `Reachable. Models: ${r.models.join(", ") || "none installed"}`
      : `Reachable. GPU: ${r.gpu || "?"}${r.vram_total_gb ? " · " + r.vram_total_gb + " GB" : ""}`, true);
    else msg($("#testMsg"), `Not reachable: ${r.error}`, false);
  } catch (e) { msg($("#testMsg"), e.message, false); }
}
$("#testOllama").onclick = () => test("ollama");
$("#testComfy").onclick = () => test("comfyui");
async function saveCfg(save) {
  try {
    const r = await call("POST", "/api/setup/config", { text: $("#cfgText").value, save });
    msg($("#cfgMsg"), r.ok ? r.message : r.error, r.ok);
    if (r.ok && save) loadConfig();
  } catch (e) { msg($("#cfgMsg"), e.message, false); }
}
$("#cfgValidate").onclick = () => saveCfg(false);
$("#cfgSave").onclick = () => saveCfg(true);
// ---------------------------------------------------------------- agents and models
let CAT = null, polling = null;
const jobBusy = (j) => j && (j.status === "running" || j.status === "window");
// Keep the same details open when installation progress refreshes.
function refreshCards(selector, html) {
  const open = new Set([...document.querySelectorAll(selector + " details[open]")].map((d) => d.dataset.detail));
  $(selector).innerHTML = html;
  for (const d of document.querySelectorAll(selector + " details[data-detail]")) d.open = open.has(d.dataset.detail);
}
function jobLine(j) {
  if (!j) return "";
  const pct = j.progress != null ? Math.round(j.progress) : null;
  const label = j.status === "window" ? "Installing in its own window…" : j.status === "running" ? (pct != null ? `Working… ${pct}%` : "Working…")
    : j.status === "done" ? "Done" : "Failed";
  const log = (j.log || []).join("\n");
  return `<div class="job"><span class="${j.status === "failed" ? "bad" : j.status === "done" ? "ok" : ""}">${esc(label)}</span>
    ${pct != null && jobBusy(j) ? `<div class="bar big"><i style="width:${pct}%"></i></div>` : ""}
    ${log ? `<details data-detail="log-${esc(j.kind)}-${esc(j.target)}"><summary>Details and progress log</summary><pre class="cmd">${esc(log)}</pre></details>` : ""}</div>`;
}
// GPT on the ChatGPT plan: one badge for the Codex card and the GPT box.
function gptBadge(g) {
  if (!g.installed) return ["not installed", ""];
  if (!g.enabled) return ["installed · off in the config", ""];
  if (g.limited_until) {
    const t = new Date(g.limited_until * 1000), far = t - Date.now() > 20 * 3600e3;
    return ["limit reached, expected back around " + t.toLocaleString([], far ? { weekday: "short", hour: "numeric", minute: "2-digit" } : { hour: "numeric", minute: "2-digit" }), "warn"];
  }
  return g.signed_in ? ["installed · signed in", "ok"] : ["installed · not signed in", "warn"];
}
function renderGpt(g) {
  if (!$("#gptBox") || !g) return;   // an old cached setup.html has no such box
  const [text, cls] = gptBadge(g);
  $("#gptBadge").textContent = text; $("#gptBadge").className = "badge " + cls;
  if (savingGpt) return;
  const primary = $("#gptPrimary"), backup = $("#gptBackup");
  if (primary) primary.checked = !!g.primary;
  backup.checked = g.backup;
  backup.disabled = !!g.primary;
}
let savingGpt = false;
for (const box of document.querySelectorAll("#gptPrimary, #gptBackup")) box.onchange = async () => {
  const primary = $("#gptPrimary"), backup = $("#gptBackup");
  savingGpt = true;
  if (primary) primary.disabled = true;
  backup.disabled = true;
  try {
    const result = await call("POST", "/api/setup/gpt", { backup: backup.checked, primary: primary?.checked });
    if (primary && result.primary !== primary.checked) throw new Error("Update Workforce to change the preferred provider.");
    loadStatus();
    msg($("#gptMsg"), primary?.checked ? "Saved. GPT will handle Claude roles." : backup.checked ? "Saved. Claude is preferred with GPT as backup." : "Saved. GPT backup is off.", true);
  } catch (err) { box.checked = !box.checked; msg($("#gptMsg"), err.message, false); }
  finally {
    savingGpt = false;
    if (primary) primary.disabled = false;
    backup.disabled = !!primary?.checked;
  }
};
// Extra research sources (YouTube, feeds). Guarded: an old cached setup.html has no such box.
function renderReach(r, jobs) {
  if (!$("#reachBox") || !r) return;
  const job = (jobs || []).find((j) => j.target === "reach"), busy = jobBusy(job);
  const [text, cls] = !r.web ? ["web access is off in the config", "warn"] : !r.enabled ? ["off", ""]
    : r.installed ? ["on", "ok"] : ["on · YouTube not installed", "warn"];
  $("#reachBadge").textContent = text; $("#reachBadge").className = "badge " + cls;
  $("#reachOn").disabled = false; $("#reachOn").checked = r.enabled;
  $("#reachGet").hidden = r.installed;
  $("#reachInstall").disabled = busy;
  $("#reachInstall").textContent = busy ? "Installing…" : "Install";
  if (job && job.status === "failed") msg($("#reachMsg"), "The install didn't work: " + job.log.slice(-2).join(" "), false);
}
if ($("#reachBox")) {
  $("#reachOn").onchange = async (e) => {
    const box = e.target, want = box.checked;
    box.disabled = true;
    try {
      const r = await call("POST", "/api/setup/reach", { enabled: want });
      renderReach(r, []);
      msg($("#reachMsg"), !want ? "Saved. Staff don't get these sources." : r.installed ? "Saved. Staff can use these from their next step."
        : "Saved. Feeds work now; press Install for YouTube.", true);
    } catch (err) { box.checked = !want; box.disabled = false; msg($("#reachMsg"), err.message, false); }
  };
  $("#reachInstall").onclick = async () => {
    msg($("#reachMsg"), "Installing. This takes a minute or two.", true);
    try { await call("POST", "/api/setup/reach/install", {}); loadCatalog(); }
    catch (err) { msg($("#reachMsg"), err.message, false); }
  };
}
let AGENT_MODELS = {}, modelPick = "";   // what Hermes can be set to; what the boss picked but hasn't applied yet
function modelChooser(key, busy) {
  const c = AGENT_MODELS[key];
  if (!c) return "";
  if (!c.models.length) return `<span class="hint">To choose its model, start Ollama and download a model below.</span>`;
  if (modelPick === c.current) modelPick = "";   // applied
  const { now, sel, blocked, note } = modelPicked(c);
  const opts = c.models.map((m) => `<option value="${esc(m.model)}"${m === sel ? " selected" : ""}${m.on ? "" : " disabled"}>${esc(m.model)} · ${m.size_gb} GB${m === now ? " · in use" : ""}${m.on ? "" : " · turned off"}</option>`);
  if (!sel) opts.unshift(`<option value="" selected disabled>Choose a model…</option>`);
  return `<div class="acts"><select data-agentmodel="${key}" aria-label="Model to use" style="flex:1;min-width:0;width:auto" ${busy ? "disabled" : ""}>${opts.join("")}</select>
      <button class="btn small" data-usemodel="${key}" ${busy || blocked ? "disabled" : ""}>Use this model</button></div>
    <span class="hint" role="status" data-modelnote="${key}" style="color:var(--amber)" ${note ? "" : "hidden"}>${esc(note)}</span>`;
}
function modelPicked(c) {   // the model shown in the list; blocked: "Use this model" has nothing to do (fix: it has, for the one in use)
  const now = c.models.find((m) => m.model === c.current), sel = c.models.find((m) => m.model === modelPick) || now;
  return { now, sel, blocked: !sel || !sel.on || (sel === now && !c.fix), note: sel ? [sel === now ? c.fix : "", sel.note].filter(Boolean).join(" ") : "" };
}
function pickModel(list) {   // only the note and the button change: drawing the card again would take the keyboard off the list
  const key = list.dataset.agentmodel, box = document.querySelector(`[data-modelnote="${key}"]`);
  modelPick = list.value;
  const { blocked, note } = modelPicked(AGENT_MODELS[key]);
  document.querySelector(`[data-usemodel="${key}"]`).disabled = blocked;
  box.textContent = note; box.hidden = !note;
}
let askingModels = false;
async function loadAgentModels() {   // separate: with Ollama off this takes seconds, and the cards must not wait for it
  if (askingModels || !CAT.items.some((a) => a.key === "hermes" && a.installed)) return;
  askingModels = true;
  try { AGENT_MODELS = await call("GET", "/api/agents/models"); drawAgents(); } catch { /* keep the last list */ }
  askingModels = false;
}
function agentCard(a) {
  const gpt = a.key === "codex" ? CAT.gpt : null;
  const busy = jobBusy(a.job);
  const settingUp = a.job && a.job.kind === "setup" && jobBusy(a.job);
  const rd = a.ready;   // OpenClaw and Hermes: are they set up to use a model?
  const badge = busy ? `<span class="badge warn">${settingUp ? "setting up" : "installing"}</span>`
    : !a.installed ? `<span class="badge">not installed</span>`
    : gpt ? `<span class="badge ${gptBadge(gpt)[1]}">${esc(gptBadge(gpt)[0])}</span>`
    : rd && !rd.ready ? `<span class="badge warn">installed · not set up</span>`
    : rd ? `<span class="badge ok">installed · set up</span>` : `<span class="badge ok">installed</span>`;
  const acts = [];
  if (!a.installed && a.command) acts.push(`<button class="btn small primary" data-install="${a.key}" ${busy ? "disabled" : ""}>Install</button>`);
  if (a.installed && rd && !rd.ready) acts.push(`<button class="btn small primary" data-autosetup="${a.key}" ${busy ? "disabled" : ""}>Set up automatically</button>`);
  if (a.installed && rd && rd.ready) acts.push(`<button class="btn small" data-autosetup="${a.key}" data-force="1" ${busy ? "disabled" : ""} title="Point it at your local Ollama again">Set up again</button>`);
  if (a.installed && gpt) acts.push(`<button class="btn small${gpt.signed_in ? "" : " primary"}" data-setup="codex">${gpt.signed_in ? "Sign in again" : "Sign in with ChatGPT"}</button>`);
  else if (a.installed && a.setup) acts.push(`<button class="btn small" data-setup="${a.key}">${rd ? "Open its setup wizard" : "Run first-time setup"}</button>`);
  if (a.installed && a.command) acts.push(`<button class="btn small" data-install="${a.key}" ${busy ? "disabled" : ""}>Update</button>`);
  if (!a.command && !a.installed) acts.push(`<span class="hint">No one-click installer here${a.docs ? `: see <code>${esc(a.docs)}</code>` : "."}</span>`);
  if (a.custom) acts.push(`<button class="btn small danger" data-remove="${a.key}" style="margin-left:auto">Remove</button>`);
  return `<div class="agent"><div class="row"><b>${esc(a.name)}</b><span style="margin-left:auto">${badge}</span></div>
    <span class="hint">${esc(a.what)}</span>
    ${a.installed && rd ? `<span class="hint">${esc(rd.detail)}${rd.ready ? "" : " Workforce sets it up on your local Ollama when it starts, or click Set up automatically."}</span>`
      : gpt && gpt.reason ? `<span class="hint">${esc(gpt.reason)}</span>` : a.installed && a.setup_note && !(gpt && gpt.signed_in) ? `<span class="hint">${esc(a.setup_note)}</span>` : ""}
    ${a.installed && rd ? modelChooser(a.key, busy) : ""}
    <div class="acts">${acts.join("")}</div>
    ${a.command || a.tier ? `<details data-detail="agent-${esc(a.key)}"><summary>Details${a.command ? " and install command" : ""}</summary>
      ${a.tier ? `<div>Role in settings <code>${esc(a.tier)}</code></div>` : ""}
      ${a.command ? `<pre class="cmd">${esc(a.command)}</pre>` : ""}</details>` : ""}
    ${jobLine(a.job)}</div>`;
}
// One installed model: what it takes, whether it fits the graphics card, and the switch and Uninstall button.
function memoryText(v) {
  if (!v) return "";
  const ctx = v.ctx ? ` with a ${Math.round(v.ctx / 1024)}K context` : "";
  const amount = v.part ? `Needs at least ${v.gb} GB of graphics memory, plus its context (Ollama doesn't say how much)` : v.estimate ? `Needs about ${v.gb} GB of graphics memory${ctx} (estimate)` : `Loaded now: ${v.gb} GB of memory${ctx}`;
  const [fit, cls] = v.spill ? [`${v.spill} GB of it is in slower system memory`, "warn"]
    : { fits: ["fits your card", "ok"], tight: ["tight fit", "warn"], big: ["too big for your card: part of it runs in slower system memory", "bad"] }[v.fit] || ["", ""];
  return `<span>${amount}${v.estimate && v.loaded ? ". Loaded now" : ""}</span>${fit ? `<span class="badge ${cls}">${fit}</span>` : ""}`;
}
function installedRow(i, up) {
  const who = [i.used_by.length ? `${i.used_by.length} staff role${i.used_by.length > 1 ? "s" : ""}` : "", i.agent].filter(Boolean).join(" and ");
  const why = !i.on ? (i.off_with ? `Off together with ${i.off_with}.` : "Off. Staff do not use this model.")
    : who ? `Used by ${who}.` : i.copy ? "Not used now." : "No roles use this model yet. Team leads can still choose it.";
  const shared = i.shares_with.length ? `Shares its download with ${i.shares_with.join(", ")}.` : "";
  return `<div class="mrow inst${i.on ? "" : " off"}"><div class="minfo"><b>${esc(i.model)}</b>
      <span class="sub">${esc(why)}${i.copy ? " A long-memory copy Workforce made for Hermes." : ""}</span>
      ${i.used_by.length || i.instead ? `<details data-detail="installed-${esc(i.host)}-${esc(i.model)}"><summary>Details</summary>
        ${i.used_by.length ? "Roles in settings: " + esc(i.used_by.join(", ")) : ""} ${esc(i.instead)}</details>` : ""}</div>
    <div class="minfo sub">${i.disk_gb != null ? `<span>${i.disk_gb} GB on disk. ${esc(shared)}</span>` : ""}${memoryText(i.memory)}</div>
    <div class="macts"><label title="Off: it stays on disk, but staff don't use it"><input type="checkbox" data-model-on="${esc(i.model)}"
        ${i.on ? "checked" : ""} ${i.off_with ? "disabled" : ""}> ${i.on ? "On" : "Off"}</label>
      <button class="btn small danger" data-uninstall="${esc(i.model)}" data-host="${esc(i.host)}" ${up ? "" : "disabled"}>Uninstall</button></div></div>`;
}
function modelRows(m, host) {
  const jobs = (CAT.jobs || []).filter((j) => j.kind === "model");
  const right = (model) => {
    const j = jobs.find((x) => x.target === model);
    return jobBusy(j) ? jobLine(j)
      : `<button class="btn small" data-pull="${esc(model)}">Download</button>${j && j.status === "failed" ? jobLine(j) : ""}`;
  };
  const row = (model, why, extra, rightHtml) => `<div class="mrow"><b>${esc(model)}</b><div class="sub">${why}</div>
      <span class="sub">${extra}</span><span>${rightHtml}</span></div>`;
  const have = new Set((m.installed || []).map((i) => i.model));
  const installed = (m.installed || []).filter((i) => !host || i.host === host.name);
  const box = (m.machines || {})[host && host.name] || {};
  const out = [];
  out.push(`<div class="section-h">Installed on ${host && hostLabel(host) !== "This computer" ? esc(hostLabel(host)) : "this computer"}</div>`);
  if (installed.length && box.disk_gb != null) out.push(`<div class="hint">${installed.length} model${installed.length === 1 ? " takes" : "s take"} ${box.disk_gb} GB of disk space together`
    + `${installed.some((i) => i.shares_with.length) ? ", counting shared downloads once" : ""}.${box.card_gb ? ` Your graphics card has ${box.card_gb} GB of memory.` : ""}</div>`);
  out.push(installed.length ? installed.map((i) => installedRow(i, CAT.mock || host.up)).join("")
    : `<div class="hint">No models yet. Download one below.</div>`);
  const missing = m.tier_models.filter((t) => !t.present);
  if (missing.length) {
    out.push(`<div class="section-h">Missing models from your settings (optional)</div>`);
    out.push(missing.map((t) => {
      const using = [...new Set(Object.values(t.using || {}))];
      const why = (using.length ? "Using " + using.map((mod) => `<b>${esc(mod)}</b>`).join(", ") + " instead." : "This model is listed in your settings.") +
        `<details data-detail="missing-${esc(t.model)}"><summary>Details</summary>Roles in settings: ${esc(t.tiers.join(", "))}</details>`;
      const rec = m.recommended.find((r) => r.model === t.model);
      const big = (m.too_big || []).find((x) => x.model === t.model);
      if (big) return row(t.model, `${why} Too big for this computer: it needs about ${big.need} GB of graphics memory and your card has ${big.card} GB.`, "", "");
      return row(t.model, why, rec ? esc([rec.size, rec.fits ? "needs " + rec.fits : ""].filter(Boolean).join(" · ")) : "", right(t.model));
    }).join(""));
  }
  const recs = m.recommended.filter((r) => !have.has(r.model) && !missing.some((t) => t.model === r.model));
  if (recs.length) {
    out.push(`<div class="section-h">Recommended (optional)</div>`);
    out.push(recs.map((r) => row(r.model, esc(r.good_for), esc([r.size, r.fits ? "needs " + r.fits : ""].filter(Boolean).join(" · ")), right(r.model))).join(""));
  }
  return out.join("");
}
function drawAgents() {
  if (document.activeElement?.matches("[data-agentmodel]")) return;   // not while that list is open
  refreshCards("#agents", CAT.items.map(agentCard).join(""));
}
document.addEventListener("change", (e) => { if (e.target.dataset.agentmodel) pickModel(e.target); });
const hostLabel = (h) => h.name === "main" || /localhost|127\.0\.0\.1/.test(h.url) ? "This computer" : h.name;
function modelMsg(text, ok) { msg($("#modelMsg"), text, ok); $("#modelMsg").scrollIntoView({ block: "nearest" }); }
async function switchModel(box) {
  const model = box.dataset.modelOn, on = box.checked, i = CAT.models.installed.find((x) => x.model === model);
  const after = (i && i.if_off) || {};
  if (!on && !after.problem && after.text && !confirm(`Turn off ${model}? It stays on disk.\n\n${after.text}`)) { box.checked = true; return; }
  box.disabled = true;
  try { modelMsg((await call("POST", "/api/install/model/switch", { model, on })).message, true); }
  catch (e) { modelMsg(e.message, false); }
  loadCatalog(); loadStatus(); loadFound();
}
async function uninstallModel(btn) {
  const body = { model: btn.dataset.uninstall, host: btn.dataset.host };
  btn.disabled = true;
  try {
    const { ask } = await call("POST", "/api/install/model/uninstall", body);
    if (confirm(ask)) {
      modelMsg(`Uninstalling ${body.model}…`, true);
      modelMsg((await call("POST", "/api/install/model/uninstall", { ...body, confirm: true })).message, true);
    }
  } catch (e) { modelMsg(e.message, false); }
  loadCatalog(); loadStatus(); loadFound();
}
$("#models").addEventListener("change", (e) => { if (e.target.dataset.modelOn) switchModel(e.target); });
async function loadCatalog() {
  try { CAT = await call("GET", "/api/install/catalog"); } catch { return; }
  drawAgents();
  loadAgentModels();
  renderGpt(CAT.gpt);
  renderReach(CAT.reach, CAT.jobs);
  const m = CAT.models, hosts = m.hosts || [];
  const sel = $("#modelHost"), keep = sel.value;
  sel.innerHTML = hosts.map((h) => `<option value="${esc(h.name)}">${esc(hostLabel(h))}</option>`).join("");
  if (keep && hosts.some((h) => h.name === keep)) sel.value = keep;
  sel.style.display = hosts.length > 1 ? "" : "none";
  const host = hosts.find((h) => h.name === sel.value) || hosts[0];
  const warn = $("#ollamaWarn");
  if (!hosts.length) msg(warn, "Ollama is turned off in the configuration.", false);
  else if (host && host.up === false && !CAT.mock) msg(warn, "Ollama isn't running on this computer. Install it above (or start it), then download models here.", false);
  else { warn.textContent = ""; warn.className = "msg"; }
  refreshCards("#models", modelRows(m, host));
  $("#modelList").innerHTML = m.recommended.map((r) => `<option value="${esc(r.model)}">`).join("");
  const busy = CAT.jobs.some(jobBusy);
  if (busy && !polling) polling = setInterval(loadCatalog, 1500);
  if (!busy && polling) { clearInterval(polling); polling = null; loadStatus(); }
}
async function pull(model) {
  try {
    await call("POST", "/api/install/model", { model, host: $("#modelHost").value || null });
    msg($("#modelMsg"), `Downloading ${model}. Large models take a while; you can keep using Workforce.`, true);
  } catch (e) { msg($("#modelMsg"), e.message, false); }
  loadCatalog();
}
document.addEventListener("click", async (e) => {
  const t = e.target.closest("button"); if (!t) return;
  try {
    if (t.dataset.install) { t.disabled = true; await call("POST", "/api/install/agent", { key: t.dataset.install }); loadCatalog(); }
    else if (t.dataset.autosetup) { t.disabled = true; await call("POST", "/api/agents/setup", { key: t.dataset.autosetup, force: !!t.dataset.force }); setTimeout(loadCatalog, 400); }
    else if (t.dataset.usemodel) {
      const model = document.querySelector(`[data-agentmodel="${t.dataset.usemodel}"]`).value;
      t.disabled = true; await call("POST", "/api/agents/setup", { key: t.dataset.usemodel, model }); setTimeout(loadCatalog, 400);
    }
    else if (t.dataset.start) {
      t.disabled = true;
      const r = await call("POST", "/api/setup/start", { what: t.dataset.start, index: +(t.dataset.idx || 0) });
      msg($("#foundMsg"), r.ok ? r.message : r.error, r.ok);
      setTimeout(loadFound, 6000); setTimeout(loadStatus, 6000);
    }
    else if (t.dataset.setup) { const r = await call("POST", "/api/install/setup", { key: t.dataset.setup }); alert(r.message); }
    else if (t.dataset.uninstall) uninstallModel(t);
    else if (t.dataset.pull) { t.disabled = true; pull(t.dataset.pull); }
    else if (t.dataset.remove) {
      if (!confirm(`Remove the ${t.dataset.remove} agent type? This doesn't uninstall the program.`)) return;
      const r = await call("DELETE", "/api/install/custom_agent/" + encodeURIComponent(t.dataset.remove));
      if (!r.ok) alert(r.error); loadCatalog();
    }
  } catch (err) { alert(err.message); loadCatalog(); }
});
// ------------------------------------------------------------------ what's already on this computer
function foundLine(ok, title, text, acts = "") {
  return `<div class="fline"><span class="dot ${ok === true ? "up" : ok === false ? "down" : "unk"}"></span><b>${title}</b>
    <span class="meta">${text}</span>${acts ? `<span class="acts">${acts}</span>` : ""}</div>`;
}
// Share a pending discovery request so slow scans survive the 15-second poll.
let pendingScan;
function loadFound() {
  if (!pendingScan) {
    $("#scanAgain").disabled = true;
    $("#scanStatus").textContent = "Scanning this computer...";
    pendingScan = discoverLocalTools().finally(() => {
      pendingScan = null;
      $("#scanAgain").disabled = false;
    });
  }
  return pendingScan;
}
async function discoverLocalTools() {
  const status = $("#scanStatus");
  const scan = new AbortController();
  const timeout = setTimeout(() => scan.abort(), 35000);
  let d;
  try {
    d = await call("GET", "/api/setup/discover", undefined, scan.signal);
  } catch {
    status.textContent = "Scan failed. Select Scan again to retry." +
      ($("#found").innerHTML ? " Showing the last successful scan." : "");
    return;
  } finally {
    clearTimeout(timeout);
  }
  status.textContent = "";
  const local = (h) => /localhost|127\.0\.0\.1|\[::1\]/.test(h.url);
  const ol = d.hosts.filter((h) => h.kind === "ollama" && local(h)), cu = d.hosts.filter((h) => h.kind === "comfyui" && local(h));
  const olUp = ol.find((h) => h.up), cuUp = cu.find((h) => h.up);
  const lines = [];
  if (olUp) lines.push(foundLine(true, "Ollama", `running at ${esc(olUp.url)} · ${olUp.models.length} model${olUp.models.length === 1 ? "" : "s"} installed${olUp.models.length ? ": " + esc(olUp.models.slice(0, 6).join(", ")) + (olUp.models.length > 6 ? "…" : "") : " (download one in section 3)"}`));
  else if (d.ollama.bin || d.ollama.app) lines.push(foundLine(false, "Ollama", `installed (${esc(d.ollama.app || d.ollama.bin)}) but not running.`, `<button class="btn small primary" data-start="ollama">Start Ollama</button>`));
  else lines.push(foundLine(null, "Ollama", "not found on this computer. Install it in section 3."));
  if (cuUp) {
    const ck = d.checkpoint ? ` · images use <code>${esc(d.checkpoint)}</code>` + (d.wanted_checkpoint ? ` (${esc(d.wanted_checkpoint)} isn't installed)` : "") : "";
    lines.push(foundLine(true, "ComfyUI", `running at ${esc(cuUp.url)}${cuUp.found_at ? " (found it there)" : ""}${cuUp.gpu ? " · " + esc(cuUp.gpu) : ""} · ${cuUp.checkpoints.length} checkpoint${cuUp.checkpoints.length === 1 ? "" : "s"}${ck}`));
  } else if (d.comfy_installs.length) {
    d.comfy_installs.forEach((c, i) => lines.push(foundLine(false, esc(c.label), `found at <code>${esc(c.path)}</code>, not running.${c.note ? " " + esc(c.note) : ""}${c.checkpoints_on_disk && c.checkpoints_on_disk.length ? ` ${c.checkpoints_on_disk.length} checkpoint(s).` : ""}`,
      c.can_start ? `<button class="btn small primary" data-start="comfyui" data-idx="${i}">Start ComfyUI</button>` : "")));
  } else lines.push(foundLine(null, "ComfyUI", `not found (looked on ports 8188 and 8000, and for ComfyUI folders in your home folder, Desktop, Downloads and drives). Get ComfyUI Desktop from <code>comfy.org/download</code>, or add its address under <code>comfyui: hosts:</code> in the config.`));
  const ag = d.agents || {};
  ["openclaw", "hermes"].forEach((k) => {
    const a = ag[k]; if (!a || !a.installed) return;
    lines.push(foundLine(a.ready, k === "openclaw" ? "OpenClaw" : "Hermes", esc(a.detail) + (a.ready ? "" : " Workforce is setting it up (see section 3)."), a.ready ? "" : `<button class="btn small" data-autosetup="${k}">Set up now</button>`));
  });
  $("#found").innerHTML = lines.join("") + (d.notes.length ? `<ul class="fnotes">${d.notes.slice(-6).map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : "");
}
$("#scanAgain").onclick = async () => { $("#scanStatus").textContent = "Scanning this computer..."; await loadFound(); loadStatus(); loadCatalog(); };
loadFound(); setInterval(loadFound, 15000);

$("#modelGet").onclick = () => { const m = $("#modelName").value.trim(); if (m) { pull(m); $("#modelName").value = ""; } };
$("#modelHost").onchange = loadCatalog;
$("#caAdd").onclick = async () => {
  const v = (id) => $(id).value.trim();
  const body = { name: v("#caName"), label: v("#caLabel"), bin: v("#caBin"), args: v("#caArgs"), prompt_via: $("#caVia").value,
    output: $("#caOut").value, model: v("#caModel"), model_args: v("#caModelArgs"), use_for: v("#caUse"),
    install_windows: v("#caWin"), install_unix: v("#caUnix"), setup: v("#caSetup") };
  try {
    const r = await call("POST", "/api/install/custom_agent", body);
    if (!r.ok) return msg($("#caMsg"), r.error, false);
    msg($("#caMsg"), r.installed ? `Added. Managers can now hire ${r.name}.` : `Added. Install it above to make it hireable.`, true);
    loadCatalog();
  } catch (e) { msg($("#caMsg"), e.message, false); }
};

// Approvals: which risky actions wait for the boss. Guarded: an old cached setup.html has no such section.
function renderApprovals(a) {
  const list = $("#apprList");
  if (!list) return;
  const on = new Set(a.selected || []);
  const labels = { spend: "Assign someone a paid model", shell: "Run commands on this computer" };
  refreshCards("#apprList", (a.categories || []).map((c) => `<div>
    <label><input type="checkbox" data-appr="${esc(c.key)}"${on.has(c.key) ? " checked" : ""}>
      <span>${esc(labels[c.key] || c.label)}${c.tools.length ? "" : " (not available yet)"}</span></label>
    ${c.tools.length ? `<details class="hint" data-detail="approval-${esc(c.key)}"><summary>Details</summary>${esc(c.tools.join(", "))}</details>` : ""}
    </div>`).join(""));
  const n = (a.categories || []).filter((c) => on.has(c.key)).length;
  if ($("#apprBadge")) { $("#apprBadge").textContent = n ? `${n} on` : "off"; $("#apprBadge").className = "badge" + (n ? " ok" : ""); }
}
async function loadApprovals() {
  if (!$("#apprList")) return;
  try { renderApprovals(await call("GET", "/api/setup/approvals")); } catch (e) { msg($("#apprMsg"), e.message, false); }
}
if ($("#apprList")) $("#apprList").addEventListener("change", async () => {
  const categories = [...document.querySelectorAll("[data-appr]")].filter((x) => x.checked).map((x) => x.dataset.appr);
  try {
    const a = await call("POST", "/api/setup/approvals", { categories });
    renderApprovals(a);
    msg($("#apprMsg"), categories.length ? "Saved. These now wait for your approval." : "Saved. Nothing waits for approval.", true);
  } catch (e) { msg($("#apprMsg"), e.message, false); }
});

loadStatus(); loadConfig(); loadCatalog(); loadApprovals();
setInterval(loadStatus, 10000);
setInterval(() => { if (!polling) loadCatalog(); }, 10000);

// Backups are shared across businesses. Only poll while a copy is running.
if ($("#backups")) {
  const folder = $("#backupFolder"), pick = $("#backupPick"), badge = $("#backupBadge"), notice = $("#backupMsg");
  let state, busy = false, timer;
  function controls() {
    const locked = busy || !state || state.running;
    const dirty = folder.value.trim() !== (state?.folder || "");
    folder.disabled = locked;
    $("#backupRefresh").disabled = busy;
    $("#backupSave").disabled = locked || !dirty || !folder.value.trim();
    $("#backupToggle").disabled = locked || dirty || (!state?.folder && !state?.on);
    $("#backupNow").disabled = locked || dirty || !state?.folder;
    pick.disabled = $("#backupRestore").disabled = locked || dirty || !pick.value;
  }
  function stamp(ts, bytes) {
    if (ts && bytes == null) return new Date(ts * 1000).toLocaleString();
    return ts ? new Date(ts * 1000).toLocaleString() + " · " + sized(bytes) : "No backup yet";
  }
  function sized(bytes) {
    return bytes >= 1048576 ? (bytes / 1048576).toFixed(1) + " MB" : Math.ceil(bytes / 1024) + " KB";
  }
  function leftOut(left) {
    if (!left?.files) return "";
    const what = left.files === 1 ? "1 large or ignored file" : left.files + " large or ignored files";
    return `<div class="warn">${esc(what + " (" + sized(left.size) + ")" + (left.files === 1 ? " isn't" : " aren't") + " in the backup.")}</div>`;
  }
  function render(data) {
    state = data;
    folder.value = data.folder || "";
    badge.textContent = data.running ? "Backing up…" : data.on ? "On" : "Off";
    badge.className = "badge" + (data.on ? " ok" : "");
    $("#backupToggle").textContent = data.on ? "Turn off backups" : "Turn on backups";
    $("#backupWarning").textContent = data.warning || "";
    $("#backupList").innerHTML = !data.folder ? "" : data.businesses.map(b =>
      `<div><b>${esc(b.name)}</b> <span>· ${esc(stamp(b.last_ts, b.size))}</span>${b.error ? `<div class="bad">${esc(b.error)}</div>` : ""}${leftOut(b.left_out)}</div>`).join("");
    const previous = pick.value;
    pick.replaceChildren(...data.found.map(f => new Option(f.name + " · " + stamp(f.ts, f.size), f.key)));
    if (data.found.some(f => f.key === previous)) pick.value = previous;
    $("#backupCopies").hidden = !data.found.length;
    if (data.running) timer = setTimeout(() => update(), 2000);
  }
  async function update(path = "", body) {
    if (busy) return;
    clearTimeout(timer);
    busy = true;
    controls();
    notice.textContent = "";
    let restored = "";
    try {
      const result = await call(body ? "POST" : "GET", "/api/backups" + path, body);
      if (path === "/restore") {
        restored = "Restored " + result.name + " as a new, paused business.";
        msg(notice, restored, true);
        render(await call("GET", "/api/backups"));
      } else {
        const finished = state?.running && !result.running;
        render(result);
        if (finished && !result.businesses.some(b => b.error)) msg(notice, "Backup finished.", true);
        else if (body?.folder) msg(notice, result.on ? "Folder saved." : "Folder saved. Turn on backups to run automatically.", true);
      }
    } catch (e) {
      if (!state || state.running || restored) {
        state = null;
        badge.textContent = "Status unavailable";
      }
      msg(notice, (restored ? restored + " " : "") + (e.message === "Failed to fetch" ?
        "Could not reach Workforce. Check the connection and refresh." : e.message), false);
    } finally {
      busy = false;
      controls();
    }
  }
  folder.oninput = controls;
  $("#backupForm").onsubmit = e => {
    e.preventDefault();
    if (!$("#backupSave").disabled) update("", {folder: folder.value.trim()});
  };
  $("#backupRefresh").onclick = () => update();
  $("#backupToggle").onclick = () => update("", {on: !state.on});
  $("#backupNow").onclick = () => update("/now", {});
  $("#backupRestore").onclick = () => {
    if (confirm("Restore " + pick.selectedOptions[0].text + " as a new, paused business? Existing businesses stay unchanged.")) {
      update("/restore", {key: pick.value});
    }
  };
  update();
}
