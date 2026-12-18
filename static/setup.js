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

const AGENTS = [
  { key: "claude_code", name: "Claude Code", tier: "coder", hint: "npm install -g @anthropic-ai/claude-code && claude login",
    note: "Engineer workers. Uses your logged-in Claude account (subscription)." },
  { key: "openclaw", name: "OpenClaw", tier: "openclaw", hint: "npm install -g openclaw@latest && openclaw onboard",
    note: "Free local agent; point it at an Ollama model." },
  { key: "hermes", name: "Hermes Agent", tier: "hermes", hint: "curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash && hermes model",
    note: "Free local agent from Nous Research; choose an Ollama model with: hermes model." },
];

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
  $("#agents").innerHTML = AGENTS.map((a) => {
    const found = a.key === "claude_code" ? (s.claude_code.installed ? (s.claude_code.version || "installed") : null) : s.detected_agents[a.key];
    return `<div class="agent"><div class="row"><b>${a.name}</b><span class="badge ${found ? "ok" : ""}" style="margin-left:auto">${found ? "found" : "not found"}</span></div>
      <span class="hint">${esc(a.note)} Tier: <code>${a.tier}</code></span>
      ${found ? `<span class="hint" title="${esc(found)}">${esc(String(found).slice(0, 60))}</span>` : `<pre class="cmd">${esc(a.hint)}</pre>`}</div>`;
  }).join("");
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
loadStatus(); loadConfig();
setInterval(loadStatus, 10000);
