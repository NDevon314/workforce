// Workforce setup page: API key, GPU machines, local agents, config editor.
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
async function call(method, url, body) {
  const r = await fetch(url, { method, headers: { "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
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
  const s = await call("GET", "/api/setup/status");
  $("#modeBadge").textContent = s.mock ? "demo mode" : s.local_only ? "local-only mode" : "live";
  $("#modeBadge").className = "badge " + (s.mock ? "warn" : s.local_only ? "warn" : "ok");
  const kb = $("#keyBadge");
  if (s.has_api_key) { kb.textContent = `set ${s.key_hint || ""} · from ${s.key_source || "environment"}`; kb.className = "badge ok"; }
  else { kb.textContent = `not set (${s.key_env})`; kb.className = "badge bad"; }
  $("#secretsPath").textContent = s.secrets_path;
  $("#ollamaHosts").innerHTML = s.ollama.map((h) => hostRow(h, s.mock)).join("") || `<div class="hint">Ollama disabled in config.</div>`;
  $("#comfyHosts").innerHTML = s.comfyui.map((h) => hostRow(h, s.mock)).join("") || `<div class="hint">ComfyUI disabled in config.</div>`;
}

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
    if (r.ok) { $("#keyInput").value = ""; msg($("#keyMsg"), `Saved (${r.key_hint}). Claude tiers are available now.`, true); loadStatus(); }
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
function jobLine(j) {
  if (!j) return "";
  const pct = j.progress != null ? Math.round(j.progress) : null;
  const label = j.status === "window" ? "Installing in its own window…" : j.status === "running" ? (pct != null ? `Working… ${pct}%` : "Working…")
    : j.status === "done" ? "Done" : "Failed";
  const last = (j.log || []).slice(-1)[0] || "";
  return `<div class="job"><span class="${j.status === "failed" ? "bad" : j.status === "done" ? "ok" : ""}">${esc(label)}</span>
    ${pct != null && jobBusy(j) ? `<div class="bar big"><i style="width:${pct}%"></i></div>` : ""}
    ${last ? `<span class="last" title="${esc((j.log || []).join("\n"))}">${esc(last)}</span>` : ""}</div>`;
}
function agentCard(a) {
  const busy = jobBusy(a.job);
  const badge = busy ? `<span class="badge warn">installing</span>` : a.installed ? `<span class="badge ok">installed</span>` : `<span class="badge">not installed</span>`;
  const acts = [];
  if (!a.installed && a.command) acts.push(`<button class="btn small primary" data-install="${a.key}" ${busy ? "disabled" : ""}>Install</button>`);
  if (a.installed && a.setup) acts.push(`<button class="btn small" data-setup="${a.key}">Run first-time setup</button>`);
  if (a.installed && a.command) acts.push(`<button class="btn small" data-install="${a.key}" ${busy ? "disabled" : ""}>Update</button>`);
  if (!a.command && !a.installed) acts.push(`<span class="hint">No one-click installer here${a.docs ? `: see <code>${esc(a.docs)}</code>` : "."}</span>`);
  if (a.custom) acts.push(`<button class="btn small danger" data-remove="${a.key}" style="margin-left:auto">Remove</button>`);
  return `<div class="agent"><div class="row"><b>${esc(a.name)}</b><span style="margin-left:auto">${badge}</span></div>
    <span class="hint">${esc(a.what)}${a.tier ? ` Tier: <code>${esc(a.tier)}</code>` : ""}</span>
    ${a.installed && a.setup_note ? `<span class="hint">${esc(a.setup_note)}</span>` : ""}
    <div class="acts">${acts.join("")}</div>
    ${a.command ? `<details><summary>Show the install command</summary><pre class="cmd">${esc(a.command)}</pre></details>` : ""}
    ${jobLine(a.job)}</div>`;
}
function modelRows(m) {
  const jobs = (CAT.jobs || []).filter((j) => j.kind === "model");
  const rows = new Map();
  for (const t of m.tier_models) rows.set(t.model, { model: t.model, present: t.present, why: "Used by your " + t.tiers.join(", ") + " tier" + (t.tiers.length > 1 ? "s" : "") });
  for (const r of m.recommended) {
    const cur = rows.get(r.model) || { model: r.model, present: r.present, why: "" };
    cur.why = [r.good_for, cur.why].filter(Boolean).join(". "); cur.size = r.size; cur.fits = r.fits; rows.set(r.model, cur);
  }
  return [...rows.values()].map((r) => {
    const j = jobs.find((x) => x.target === r.model);
    const right = jobBusy(j) ? jobLine(j) : r.present ? `<span class="badge ok">downloaded</span>`
      : `<button class="btn small primary" data-pull="${esc(r.model)}">Download</button>${j && j.status === "failed" ? jobLine(j) : ""}`;
    return `<div class="mrow"><b>${esc(r.model)}</b><span class="sub">${esc(r.why)}</span>
      <span class="sub">${esc([r.size, r.fits ? "needs " + r.fits : ""].filter(Boolean).join(" · "))}</span><span>${right}</span></div>`;
  }).join("");
}
async function loadCatalog() {
  try { CAT = await call("GET", "/api/install/catalog"); } catch { return; }
  $("#agents").innerHTML = CAT.items.map(agentCard).join("");
  const m = CAT.models, hosts = m.hosts || [];
  const sel = $("#modelHost"), keep = sel.value;
  sel.innerHTML = hosts.map((h) => `<option value="${esc(h.name)}">${esc(h.name === "main" || /localhost|127\.0\.0\.1/.test(h.url) ? "This computer" : h.name)}</option>`).join("");
  if (keep && hosts.some((h) => h.name === keep)) sel.value = keep;
  sel.style.display = hosts.length > 1 ? "" : "none";
  const host = hosts.find((h) => h.name === sel.value) || hosts[0];
  const warn = $("#ollamaWarn");
  if (!hosts.length) msg(warn, "Ollama is turned off in the configuration.", false);
  else if (host && host.up === false && !CAT.mock) msg(warn, "Ollama isn't running on this computer. Install it above (or start it), then download models here.", false);
  else { warn.textContent = ""; warn.className = "msg"; }
  $("#models").innerHTML = modelRows(m);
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
    else if (t.dataset.setup) { const r = await call("POST", "/api/install/setup", { key: t.dataset.setup }); alert(r.message); }
    else if (t.dataset.pull) { t.disabled = true; pull(t.dataset.pull); }
    else if (t.dataset.remove) {
      if (!confirm(`Remove the ${t.dataset.remove} agent type? This doesn't uninstall the program.`)) return;
      const r = await call("DELETE", "/api/install/custom_agent/" + encodeURIComponent(t.dataset.remove));
      if (!r.ok) alert(r.error); loadCatalog();
    }
  } catch (err) { alert(err.message); loadCatalog(); }
});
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
    msg($("#caMsg"), r.installed ? `Added. Managers can hire it now as tier ${r.name}.` : `Added. Install it above to make it hireable.`, true);
    loadCatalog();
  } catch (e) { msg($("#caMsg"), e.message, false); }
};

loadStatus(); loadConfig(); loadCatalog();
setInterval(loadStatus, 10000);
setInterval(() => { if (!polling) loadCatalog(); }, 10000);
