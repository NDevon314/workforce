// Import tab: bring Claude Code sessions (including Nimbalyst's), Nimbalyst share links and claude.ai exports into the company.
// Loaded after app.js and uses its globals ($, esc, toast, UI, coHeaders). Names here start with imp to avoid clashes.
const IMP = { q: "", sessions: null, where: "", available: true, convs: null, open: null, lessons: {}, busy: false,
  // A pasted Nimbalyst share link holds its decryption key, so it lives only in memory here (never localStorage).
  shareUrl: "", share: null, shareMsg: "" };

async function impCall(method, url, body, raw) {
  const opts = { method, headers: { ...coHeaders() } };
  if (raw) opts.body = raw;
  else if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  const r = await fetch(url, opts);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) { const msg = d.detail || r.statusText; toast(msg, "error"); throw new Error(msg); }
  return d;
}

(function impStyles() {
  const st = document.createElement("style");
  st.textContent = `
  .imp { display: grid; gap: 14px; max-width: 1100px; }
  .impsec { background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius); padding: 14px 16px; display: grid; gap: 10px; }
  .impsec h3 { margin: 0; font-size: 14px; }
  .impsec .row { display: flex; gap: 8px; align-items: center; }
  .impsec .row input { flex: 1; width: auto; min-width: 0; }
  .impproj { margin-top: 6px; font-size: 11.5px; color: var(--muted); font-weight: 600; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
             overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .improw { display: grid; grid-template-columns: 1fr auto; gap: 6px 12px; padding: 9px 11px; background: var(--bg);
            border: 1px solid var(--line); border-radius: 8px; align-items: center; }
  .improw .t { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
  .improw .m { color: var(--muted); font-size: 11.5px; grid-column: 1; }
  .improw .b { display: flex; gap: 6px; flex-wrap: wrap; grid-row: 1 / span 2; grid-column: 2; justify-content: flex-end; }
  .implessons { grid-column: 1 / -1; display: grid; gap: 6px; padding-top: 6px; border-top: 1px solid var(--line); }
  .implessons label { display: grid; grid-template-columns: 18px 1fr; gap: 8px; align-items: start; font-size: 12.5px; }
  .implessons input[type=checkbox] { width: auto; margin-top: 3px; }
  .impshare .t { white-space: normal; }
  .impprev { grid-column: 1 / -1; display: grid; gap: 4px; font-size: 12.5px; color: var(--muted); }
  .impprev div { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .impprev b { color: var(--text); font-weight: 600; }
  @media (max-width: 760px) { .improw { grid-template-columns: 1fr; } .improw .b { grid-row: auto; grid-column: 1; justify-content: flex-start; } }`;
  document.head.appendChild(st);
})();

const impWhen = (iso) => { if (!iso) return ""; const d = new Date(iso); return isNaN(d) ? String(iso).slice(0, 16) : d.toLocaleString(); };
const impSize = (n) => (n > 1024 ** 2 ? (n / 1024 ** 2).toFixed(1) + " MB" : Math.max(1, Math.round(n / 1024)) + " KB");

async function impLoad() {
  try {
    const s = await impCall("GET", "/api/import/claude-code/sessions?q=" + encodeURIComponent(IMP.q));
    IMP.sessions = s.sessions; IMP.where = s.where; IMP.available = s.available;
  } catch { IMP.sessions = []; }
  try { IMP.convs = (await impCall("GET", "/api/import/claude-ai")).conversations; } catch { IMP.convs = []; }
}

function impLessonsBlock(key) {
  const L = IMP.lessons[key];
  if (!L) return "";
  if (!L.length) return `<div class="implessons"><span class="hint">No clear lessons found in this one.</span></div>`;
  return `<div class="implessons"><span class="hint">Tick the lessons worth keeping. You can edit them before saving.</span>
    ${L.map((c, i) => `<label><input type="checkbox" data-lchk="${esc(key)}" data-i="${i}" ${c.checked ? "checked" : ""}>
      <input data-ltxt="${esc(key)}" data-i="${i}" value="${esc(c.text)}"></label>`).join("")}
    <div class="row"><button class="btn small primary" data-imp="savelessons" data-key="${esc(key)}">Save to playbook</button>
      <button class="btn small" data-imp="closelessons" data-key="${esc(key)}">Close</button></div></div>`;
}

function impSessionsHtml() {
  if (IMP.sessions === null) return `<div class="hint">Loading…</div>`;
  if (!IMP.available) return `<div class="hint">No Claude Code sessions on this computer yet (looked in <code>${esc(IMP.where)}</code>).</div>`;
  if (!IMP.sessions.length) return `<div class="hint">${IMP.q ? "Nothing matches that search." : "No sessions found."}</div>`;
  const groups = new Map();
  for (const s of IMP.sessions) { if (!groups.has(s.project)) groups.set(s.project, []); groups.get(s.project).push(s); }
  return [...groups.entries()].map(([proj, list]) => `<div class="impproj" title="${esc(proj)}">${esc(proj)}</div>` + list.map((s) => `
    <div class="improw"><span class="t" title="${esc(s.title)}">${esc(s.title)}</span>
      <span class="b">
        <button class="btn small" data-imp="business" data-id="${s.id}" data-title="${esc(s.title)}" title="Create a new business from this session and have it write a business plan">Start a business</button>
        <button class="btn small primary" data-imp="continue" data-id="${s.id}" title="Send it to the company as a directive; a Claude Code worker can resume the session">Continue as a task</button>
        <button class="btn small" data-imp="lessons" data-id="${s.id}">Lessons…</button>
        <button class="btn small" data-imp="markdown" data-id="${s.id}" title="Save a readable copy under imports/claude-code">Copy transcript</button></span>
      <span class="m">${esc(impWhen(s.ended))} · ${s.messages} messages · ${impSize(s.size)}${s.branch ? " · branch " + esc(s.branch) : ""}</span>
      ${impLessonsBlock("cc:" + s.id)}</div>`).join("")).join("");
}

function impConvsHtml() {
  if (!IMP.convs || !IMP.convs.length) return `<div class="hint">No export imported yet.</div>`;
  return IMP.convs.slice(0, 300).map((c) => `
    <div class="improw"><span class="t" title="${esc(c.name)}">${esc(c.name)}</span>
      <span class="b"><button class="btn small" data-imp="cbusiness" data-id="${esc(c.uuid)}" data-title="${esc(c.name)}" title="Create a new business from this conversation and have it write a business plan">Start a business</button>
        <button class="btn small" data-imp="clessons" data-id="${esc(c.uuid)}">Lessons…</button>
        <button class="btn small" data-imp="cmarkdown" data-id="${esc(c.uuid)}" title="Save a readable copy under imports/claude-ai">Copy to workspace</button></span>
      <span class="m">${esc(impWhen(c.updated_at || c.created_at))} · ${c.messages} messages</span>
      ${impLessonsBlock("ai:" + c.uuid)}</div>`).join("") + (IMP.convs.length > 300 ? `<div class="hint">Showing the newest 300 of ${IMP.convs.length}.</div>` : "");
}

function impShareHtml() {
  const s = IMP.share;
  const body = !s ? (IMP.shareMsg ? `<div class="hint">${esc(IMP.shareMsg)}</div>` : "") : `
    <div class="improw impshare"><span class="t">${esc(s.title)}</span>
      <span class="b">
        <button class="btn small" data-imp="sbusiness" data-title="${esc(s.title)}" title="Create a new business from this share and have it write a business plan">Start a business</button>
        <button class="btn small primary" data-imp="scontinue" title="Send it to the company as a directive, with the transcript copied into the workspace">Continue as a task</button>
        <button class="btn small" data-imp="slessons">Lessons…</button>
        <button class="btn small" data-imp="smarkdown" title="Save a readable copy under imports/nimbalyst-share">Save transcript</button></span>
      <span class="m">${s.kind === "session" ? `Shared session · ${s.message_count} messages${s.provider ? " · " + esc(s.provider) : ""}`
        : `Shared file · ${Math.max(1, Math.round(s.chars / 1000))}k characters`}</span>
      ${s.preview.length ? `<div class="impprev">${s.preview.map((m) => `<div><b>${m.role === "user" ? "You" : "Claude"}:</b> ${esc(m.text)}</div>`).join("")}</div>` : ""}
      ${impLessonsBlock("ns:" + s.share_id)}</div>`;
  return `<section class="impsec"><h3>Nimbalyst share link</h3>
      <p class="hint" style="margin:0">Paste a link from Nimbalyst's Share menu (it looks like https://share.nimbalyst.com/share/…#key=…).
        The link's key stays on this computer; Workforce downloads the encrypted share from Nimbalyst and decrypts it here.</p>
      <div class="row"><input id="impShareUrl" type="url" autocomplete="off" spellcheck="false" placeholder="https://share.nimbalyst.com/share/…#key=…" value="${esc(IMP.shareUrl)}">
        <button class="btn small primary" data-imp="spreview">Preview</button></div>
      ${body}</section>`;
}

const impShareBody = (extra) => ({ share_id: IMP.share ? IMP.share.share_id : "", url: IMP.shareUrl, ...extra });

async function renderImport(reload = true) {
  const el = $("#view-import");
  if (reload) await impLoad();
  const keepFocus = document.activeElement && document.activeElement.id === "impSearch";
  el.innerHTML = `<div class="imp">
    ${impShareHtml()}
    <section class="impsec"><h3>Claude Code sessions</h3>
      <p class="hint" style="margin:0">Sessions from Claude Code, including ones started in Nimbalyst, saved on the computer running Workforce.
        <b>Continue as a task</b> hands one to the company; a Claude Code worker can pick up the exact session with its history.</p>
      <div class="row"><input id="impSearch" placeholder="Search sessions by prompt, project or id" value="${esc(IMP.q)}">
        <button class="btn small" data-imp="refresh">↻</button></div>
      ${impSessionsHtml()}</section>
    <section class="impsec"><h3>claude.ai conversations</h3>
      <p class="hint" style="margin:0">On claude.ai, open Settings, then Privacy, and choose Export data. When the email arrives, download the
        .zip and upload it here (or the conversations.json inside it).</p>
      <div class="row"><button class="btn small primary" data-imp="upload">Upload export</button><input type="file" id="impFile" accept=".zip,.json" hidden>
        <span class="hint" id="impUpMsg"></span></div>
      ${impConvsHtml()}</section></div>`;
  if (keepFocus) { const i = $("#impSearch"); i.focus(); i.setSelectionRange(i.value.length, i.value.length); }
}

function impPicked(key) {
  return (IMP.lessons[key] || []).map((c, i) => {
    const chk = document.querySelector(`[data-lchk="${CSS.escape(key)}"][data-i="${i}"]`);
    const txt = document.querySelector(`[data-ltxt="${CSS.escape(key)}"][data-i="${i}"]`);
    return chk && chk.checked && txt && txt.value.trim() ? { topic: c.topic, text: txt.value.trim() } : null;
  }).filter(Boolean);
}

function impStartBusiness(source, title) {
  form({ title: "Start a business from this", submit: "Start business", fields: [
    { type: "info", text: "Workforce creates a new business, copies the full transcript into its files, and asks its Chief of Staff to turn it into a business plan (BUSINESS_PLAN.md) with departments, teams, brains and first tasks, fitted to what's installed and your limits." },
    { name: "name", label: "Business name", value: String(title || "").slice(0, 57) },
    { name: "approve", type: "select", label: "When the plan is ready", value: "yes", options: [
      { value: "yes", label: "Show me the plan and wait for my approval" }, { value: "no", label: "Start working right away" }] },
    { name: "note", type: "textarea", label: "Anything to add? (optional)", placeholder: "e.g. keep costs low, focus on online sales first" }],
    onSubmit: async (v) => {
      const r = await impCall("POST", "/api/import/start_business", { ...source, name: v.name, approve_first: v.approve !== "no", note: v.note });
      await refreshCompanies();
      switchCompany(r.company.id);
      const tab = document.querySelector('[data-view="org"]'); if (tab) tab.click();
      toast(`Started ${r.company.name}. Its Chief of Staff is writing the business plan.`, "report");
    } });
}

$("#view-import").addEventListener("click", async (e) => {
  const t = e.target.closest("[data-imp]"); if (!t || IMP.busy) return;
  const act = t.dataset.imp, id = t.dataset.id;
  IMP.busy = true; t.disabled = true;
  try {
    if (act === "refresh") await renderImport();
    else if (act === "upload") $("#impFile").click();
    else if (act === "business" || act === "cbusiness") impStartBusiness(act === "business" ? { session_id: id } : { uuid: id }, t.dataset.title || "");
    else if (act === "spreview") {
      IMP.shareUrl = ($("#impShareUrl").value || "").trim(); IMP.share = null; IMP.shareMsg = "Downloading and decrypting…";
      await renderImport(false);
      try { IMP.share = await impCall("POST", "/api/import/nimbalyst-share/preview", { url: IMP.shareUrl }); IMP.shareMsg = ""; }
      catch (err) { IMP.shareMsg = err.message; }
      await renderImport(false);
    } else if (act === "sbusiness") impStartBusiness({ share_url: IMP.shareUrl, share_id: IMP.share.share_id }, t.dataset.title || "");
    else if (act === "scontinue") {
      const note = prompt("Anything to add for the company? (optional)\nFor example: finish the checkout page first.", "");
      if (note !== null) { const r = await impCall("POST", "/api/import/nimbalyst-share/continue", impShareBody({ note })); toast(`Sent to the company, with the transcript at ${r.transcript}.`, "report"); }
    } else if (act === "smarkdown") {
      const r = await impCall("POST", "/api/import/nimbalyst-share/markdown", impShareBody());
      toast(`Saved ${r.path} in the workspace.`, "report");
    } else if (act === "slessons") {
      IMP.lessons["ns:" + IMP.share.share_id] = (await impCall("POST", "/api/import/nimbalyst-share/lessons", impShareBody())).candidates;
      await renderImport(false);
    }
    else if (act === "continue") {
      const note = prompt("Anything to add for the company? (optional)\nFor example: finish the tests, then open a pull request.", "");
      if (note !== null) { await impCall("POST", "/api/import/claude-code/continue", { session_id: id, note }); toast("Sent to the company. The Chief of Staff will brief it.", "report"); }
    } else if (act === "markdown" || act === "cmarkdown") {
      const r = act === "markdown" ? await impCall("POST", "/api/import/claude-code/markdown", { session_id: id })
        : await impCall("POST", "/api/import/claude-ai/markdown", { uuid: id });
      toast(`Saved ${r.path} in the workspace.`, "report");
    } else if (act === "lessons" || act === "clessons") {
      const key = (act === "lessons" ? "cc:" : "ai:") + id;
      const url = act === "lessons" ? `/api/import/claude-code/sessions/${id}/lessons` : `/api/import/claude-ai/${encodeURIComponent(id)}/lessons`;
      IMP.lessons[key] = (await impCall("GET", url)).candidates; await renderImport(false);
    } else if (act === "savelessons") {
      const picked = impPicked(t.dataset.key);
      if (!picked.length) toast("Tick at least one lesson.", "error");
      else { const r = await impCall("POST", "/api/import/lessons", { lessons: picked }); toast(`Saved ${r.saved} lesson${r.saved === 1 ? "" : "s"} to the playbook.`, "report"); delete IMP.lessons[t.dataset.key]; await renderImport(false); }
    } else if (act === "closelessons") { delete IMP.lessons[t.dataset.key]; await renderImport(false); }
  } catch { /* impCall already showed the error */ }
  finally { IMP.busy = false; t.disabled = false; }
});
$("#view-import").addEventListener("keydown", (e) => {
  if (e.target.id === "impShareUrl" && e.key === "Enter") { e.preventDefault(); const b = document.querySelector('[data-imp="spreview"]'); if (b) b.click(); }
});
$("#view-import").addEventListener("change", async (e) => {
  if (e.target.id !== "impFile" || !e.target.files.length) return;
  const f = e.target.files[0];
  $("#impUpMsg").textContent = `Reading ${f.name}…`;
  try {
    const r = await impCall("POST", "/api/import/claude-ai/upload", undefined, f);
    toast(`Imported ${r.conversations} conversations.`, "report"); await renderImport();
  } catch { $("#impUpMsg").textContent = ""; }
});
let impTimer = null;
$("#view-import").addEventListener("input", (e) => {
  if (e.target.id === "impShareUrl") { IMP.shareUrl = e.target.value.trim(); return; }
  if (e.target.id !== "impSearch") return;
  IMP.q = e.target.value; clearTimeout(impTimer); impTimer = setTimeout(() => renderImport(), 300);
});
