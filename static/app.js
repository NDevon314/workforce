// Workforce dashboard: live org chart, task board, files, directives and HR controls.
const S = { agents: {}, tasks: {}, questions: {}, directives: {}, routines: [], brain: [], goals: [], feed: [], logs: {}, config: { tiers: {}, hiring: {} },
            settings: { local_only: false, claude_usage: { tokens: 0, cost_usd: 0 }, claude_daily_token_budget: 0, detected_agents: {} }, compute: [],
            metrics: { agents: {}, departments: [], directives: [], tiers: [], company: {} } };
const UI = { colorBy: "status", deptSort: { key: null, dir: 1 }, playbook: null, feedFilter: "reports", view: "org", sel: null, collapsed: new Set(), hideWorkers: false, filesPath: ".", filePreview: null, openTask: null,
             logRendered: { id: null, n: 0 }, seenFeed: new Set(), ready: false,
             company: localStorage.getItem("wf.company") || null, companies: [], wsGen: 0 };
const freshState = () => ({ agents: {}, tasks: {}, questions: {}, directives: {}, routines: [], brain: [], goals: [], feed: [], logs: {}, config: { tiers: {}, hiring: {} },
  settings: { local_only: false, claude_usage: { tokens: 0, cost_usd: 0 }, claude_daily_token_budget: 0, detected_agents: {} }, compute: [],
  metrics: { agents: {}, departments: [], directives: [], tiers: [], company: {} } });

const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const now = () => Date.now() / 1000;
function ago(ts) {
  const s = Math.max(0, Math.round(now() - ts));
  if (s < 60) return s + "s"; if (s < 3600) return Math.floor(s / 60) + "m"; if (s < 86400) return Math.floor(s / 3600) + "h";
  return Math.floor(s / 86400) + "d";
}
const fmtTok = (n) => n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "k" : String(n || 0);
const clock = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
const alive = (a) => a && a.status !== "fired";
const formerStaff = () => Object.values(S.agents).filter((a) => !alive(a) && a.role_tag !== "temp");   // not short-term research helpers
// "Name (Title)", or just the name when staff are named by their title (no "Copywriter (Copywriter)")
// Same rule as the server's _title_name: whitespace collapsed, first 40 characters, "Staff" when empty.
const titleBase = (t) => (String(t || "").split(/\s+/).filter(Boolean).join(" ").slice(0, 40) || "Staff");
const titled = (a) => { const b = titleBase(a.title); return a.name === b || (a.name.startsWith(b + " ") && /^\d+$/.test(a.name.slice(b.length + 1))); };
const who = (a) => titled(a) ? a.name : `${a.name} (${a.title})`;
const nameOf = (id) => id === "human" ? "you" : id === "system" ? "system" : (S.agents[id] ? S.agents[id].name : (id || "—"));
const kids = (id) => Object.values(S.agents).filter((a) => alive(a) && a.parent_id === id).sort((a, b) => a.hired_ts - b.hired_ts);
const provOf = (a) => (S.config.tiers[a.tier] || {}).provider || a.provider;

// ---------------------------------------------------------------- API
// Every request says which business it's for: a header for fetches, ?company= for links, images and the WebSocket.
// biz: another business than the one that's open, e.g. the Inbox's cards, which come from all of them.
const coHeaders = (biz = UI.company) => (biz ? { "X-Company": biz } : {});
const co = (url, biz = UI.company) => (biz ? url + (url.includes("?") ? "&" : "?") + "company=" + encodeURIComponent(biz) : url);
async function api(method, url, body, biz = UI.company) {
  try {
    const r = await fetch(url, { method, headers: { "Content-Type": "application/json", ...coHeaders(biz) }, body: body ? JSON.stringify(body) : undefined });
    const data = await r.json().catch(() => ({}));
    if (r.status === 409 && data.code === "unknown_company" && biz === UI.company) { switchCompany(null); throw new Error("That business was archived. Showing your first business."); }
    if (!r.ok) {
      const detail = data?.detail;
      const message = Array.isArray(detail) ? detail.map((item) => item?.msg).filter(Boolean).join(". ")
        : typeof detail === "string" ? detail : detail?.message;
      throw new Error(message || `Workforce could not complete the request (HTTP ${r.status}).`);
    }
    return data;
  } catch (e) {
    const error = e instanceof TypeError && /failed to fetch|networkerror|load failed/i.test(e.message)
      ? new Error("Can't reach Workforce. Check your connection and whether Workforce is running.") : e;
    toast(error.message, "error");
    throw error;
  }
}
const post = (u, b, biz) => api("POST", u, b || {}, biz);

// ---------------------------------------------------------------- live updates
function connect() {
  const gen = ++UI.wsGen;
  if (UI.ws) { try { UI.ws.close(); } catch {} }
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + co("/ws"));
  UI.ws = ws;
  ws.onopen = () => { if (gen !== UI.wsGen) return; $("#conn").textContent = "● live"; $("#conn").className = "conn on"; };
  ws.onclose = (ev) => {
    if (gen !== UI.wsGen) return;   // an old connection, replaced by a business switch
    if (ev.code === 4404) { switchCompany(null); return; }   // that business was archived
    $("#conn").textContent = "● reconnecting…"; $("#conn").className = "conn"; setTimeout(() => gen === UI.wsGen && connect(), 1500);
  };
  ws.onmessage = (m) => {
    if (gen !== UI.wsGen) return;
    const msg = JSON.parse(m.data);
    if (msg.type === "snapshot") loadSnapshot(msg.data);
    else if (msg.type === "batch") msg.data.forEach(apply);
    schedule();
  };
}
// Workforce's own window forgets its storage when it closes, so the server remembers which business was open last.
async function openLast() {
  try {
    const r = await api("GET", "/api/companies");
    if (!UI.company) UI.company = r.last_open || null;
    UI.initialMode = r.view;
  } catch {}
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", restoreViewMode, { once: true });
  else restoreViewMode();
  if (!UI.wsGen) connect();     // a notification may have opened a business already
}
function noteOpened(id) {
  if (UI.openedNoted === id) return;    // a reconnect isn't the boss opening it again
  UI.openedNoted = id;
  fetch(`/api/companies/${encodeURIComponent(id)}/opened`, { method: "POST" }).catch(() => {});
}
window.addEventListener("focus", () => { if (UI.ready && UI.company) { UI.openedNoted = null; noteOpened(UI.company); } });   // another device may have opened another one since
function showRecovery(stamp) {
  const old = $("#recoveryBar");
  if (!stamp) { old?.remove(); return; }
  if (old?.dataset.stamp === String(stamp)) return;
  old?.remove();
  const bar = document.createElement("div");
  bar.id = "recoveryBar";
  bar.dataset.stamp = stamp;
  bar.setAttribute("role", "alert");
  const text = document.createElement("span");
  text.textContent = `Workforce restarted after an unexpected shutdown on ${new Date(stamp).toLocaleString()}. Check recent tasks for interrupted work.`;
  const button = document.createElement("button");
  button.className = "btn small";
  button.textContent = "Dismiss";
  button.onclick = async () => {
    button.disabled = true;
    try {
      const result = await post(`/api/recovery/${stamp}/dismiss`);
      if (bar.isConnected) showRecovery(result.recovery_ms);
    } catch { button.disabled = false; }
  };
  bar.append(text, button);
  $("#pausedBar").before(bar);
}
function loadSnapshot(d) {
  showRecovery(d.recovery_ms);
  S.agents = Object.fromEntries(d.agents.map((a) => [a.id, a]));
  S.tasks = Object.fromEntries(d.tasks.map((t) => [t.id, t]));
  S.questions = Object.fromEntries(d.questions.map((q) => [q.id, q]));
  S.directives = Object.fromEntries(d.directives.map((x) => [x.id, x]));
  S.feed = d.feed; S.logs = d.logs; S.config = d.config;
  S.routines = d.routines || [];
  S.brain = d.brain || [];
  S.goals = d.goals || [];
  S.shared = d.shared_lessons || [];
  if (d.settings) S.settings = d.settings;
  S.compute = d.compute || [];
  if (d.metrics) S.metrics = d.metrics;
  S.feed.forEach((f) => UI.seenFeed.add(f.id));
  UI.logRendered = { id: null, n: 0 };
  $("#mockBadge").hidden = !S.config.mock;
  if (d.company) { UI.company = d.company.id; UI.companyMeta = d.company; localStorage.setItem("wf.company", d.company.id); noteOpened(d.company.id); }
  if (d.companies) UI.companies = d.companies;
  if (location.hash === "#claude-budget" && d.company && d.settings) {
    history.replaceState(null, "", location.pathname + location.search);
    $("#claudeMeter").click();
  }
  renderCompanies();
  UI.ready = true;
  showReviewCount(0);
  refreshReviewCount();
  if (window.wfNotify) window.wfNotify.snapshot(d);   // notify.js (absent on a page cached from before it existed)
  window.wfDocuments?.refresh();
  if (window.wfChat) window.wfChat.snapshot();
  if (UI.view === "brain" && typeof renderBrain === "function") renderBrain();   // the switch drew it before the data came
  if (UI.view === "goals" && typeof renderGoals === "function") renderGoals();
  if (UI.view === "inbox") renderInbox();   // paused or resumed: the list changes without a question event
  if (UI.pendingHit && UI.pendingHit.company_id === UI.company) {   // a search result from another business
    const h = UI.pendingHit; UI.pendingHit = null; setTimeout(() => openHit(h), 0);
  }
}
function apply(ev) {
  const d = ev.data;
  if (["artifact", "question", "feed", "directive"].includes(ev.type)) window.wfDocuments?.changed();
  if (window.wfNotify) window.wfNotify.event(ev);
  if (ev.type === "request_done") window.wfReports?.refresh();
  if (["feed", "lesson", "chat_unread", "question", "models"].includes(ev.type)) window.refreshNotices?.();
  if (ev.type === "models") toast(ev.data.text, "report", true);      // the bell has it, and opens the AI models window
  if (window.wfChat && (ev.type === "question" || ev.type === "chat" || ev.type === "chat_unread" || ev.type === "agent")) setTimeout(() => window.wfChat.event(ev), 0);   // chat.js, once S is up to date
  switch (ev.type) {
    case "agent": S.agents[d.id] = d; break;
    case "task": S.tasks[d.id] = d; break;
    case "question": S.questions[d.id] = d; if (UI.view === "inbox") { clearTimeout(UI.ibxT); UI.ibxT = setTimeout(() => renderInbox(), 600); } break;
    case "directive": S.directives[d.id] = d; break;
    case "routines": S.routines = d.list || []; break;
    case "brain": S.brain = d.list || []; showReviewCount(); if (UI.view === "brain") renderBrain(); break;
    case "goals": S.goals = d.list || []; break;   // render() redraws the view and the header chip
    case "evals": if (UI.view === "evals") { clearTimeout(UI.evalT); UI.evalT = setTimeout(() => renderEvals(), 300); } break;
    case "tables":   // a row or column changed (by you or an agent): redraw, unless you're typing in the view
      if (UI.view === "tables" && (!UI.tbl || UI.tbl === d.table)) {
        clearTimeout(UI.tblT);
        UI.tblT = setTimeout(() => {
          const a = document.activeElement, busy = UI.tblEditing || (a && a.closest && a.closest("#view-tables") && /^(INPUT|SELECT|TEXTAREA)$/.test(a.tagName));
          if (!busy && !$("#modal").classList.contains("open")) renderTables();
        }, 400);
      }
      break;
    case "feed":
      if (!UI.seenFeed.has(d.id) && !S.feed.some((f) => f.id === d.id)) {
        S.feed.push(d);
        if (S.feed.length > 1000) S.feed.shift();
      }
      if (!UI.seenFeed.has(d.id)) {
        UI.seenFeed.add(d.id);
        if (d.kind === "report") toast("Report from " + nameOf(d.from_id) + ": " + popText(d.text), "report", true);
        if (d.kind === "briefing") toast("Briefing. " + popText(d.text), "report", true);
        if (d.kind === "alert" || d.kind === "question") toast(popText(d.text), "alert", true);
      }
      break;
    case "settings": S.settings = d; break;
    case "config": S.config = d; break;
    case "companies": {
      const held = questionsHeld();
      UI.companies = d.list || [];
      renderCompanies(); renderQPanel();
      if (held !== questionsHeld()) {
        window.wfChat?.event(ev);
        window.wfDocuments?.refresh();
      }
      break;
    }
    case "reload": connect(); break;   // paused or unpaused: much changed at once, so fetch everything afresh
    case "compute": S.compute = d.hosts || []; break;
    case "metrics": S.metrics = d; break;
    case "shared_playbook": S.shared = d.list || []; showReviewCount(); if (UI.view === "playbook") renderPlaybook(); break;
    case "memory": case "playbook": if (UI.view === "playbook") renderPlaybook(); break;
    case "lesson_updated": if (UI.view === "playbook") renderPlaybook(); if (UI.lhist && d.id === UI.lhist) openLessonHistory(UI.lhist); break;
    case "lesson":
      toast("New lesson: " + (d.topic ? "[" + d.topic + "] " : "") + popText(d.text), "report", true);
      if (UI.view === "playbook") renderPlaybook();
      break;
    case "artifact":
      clearTimeout(UI.galT);
      UI.galT = setTimeout(() => UI.view === "gallery" ? renderGallery() : refreshReviewCount(), 400);
      break;
    case "log": (S.logs[d.agent_id] ||= []).push(d); if (S.logs[d.agent_id].length > 600) S.logs[d.agent_id].shift(); break;
  }
}
let pending = false;
function schedule() { if (!pending) { pending = true; requestAnimationFrame(() => { pending = false; render(); }); } }

// ---------------------------------------------------------------- render: shell
function render() {
  if (!UI.ready) return;
  renderStats(); renderSettings(); renderTargets(); renderQuestions(); renderFeed();
  if (UI.view === "org") renderOrg();
  if (UI.view === "tasks") renderTasks();
  if (UI.view === "insights") renderInsights();
  if (UI.view === "goals") renderGoals();
  renderDrawer();
}
const PAID = new Set(["anthropic", "claude_code", "codex", "codex_agent"]);   // not free: Claude, and GPT on the ChatGPT plan
const isFree = (n) => !PAID.has((S.config.tiers[n] || {}).provider);
// Claude API tiers run on the API key, or with no key on the Claude subscription through Claude Code (settings.claude_via).
const viaLogin = (p) => p === "anthropic" && (S.settings || {}).claude_via === "login";
const provName = (p) => viaLogin(p) ? "claude-login" : isGpt(p) ? "gpt" : p;
const isGpt = (p) => p === "codex" || p === "codex_agent";
// What stands in for the hired tier right now, in words: a Claude upgrade, a local fallback, or GPT at Claude's limit.
const standIn = (n, hired) => isGpt((S.config.tiers[n] || {}).provider) ? { cls: "upgrade", what: "GPT, covering for Claude until its limit resets:", mode: "" }
  : isPaidTier(n) && isGpt((S.config.tiers[hired] || {}).provider) ? { cls: "upgrade", what: "Claude, while GPT use is eased off:", mode: "" }
  : isPaidTier(n) ? { cls: "upgrade", what: "cloud upgrade", mode: " (cloud mode)" } : { cls: "fallback", what: "local fallback", mode: " (local mode)" };
const viaNote = (p) => viaLogin(p) ? " · runs on your Claude subscription through Claude Code (no API key)" : "";
function modelName(a) {
  const active = S.config.tiers[a.effective_tier || a.tier] || {};
  return a.model_label || active.model || a.model || provName(active.provider || a.provider);
}
function tierChip(a) {
  const label = esc(modelName(a)), cls = esc(a.effective_tier ? standIn(a.effective_tier).cls : provOf(a));
  if (!alive(a)) return `<span class="prov ${cls}">${label}</span>`;
  return `<button type="button" class="prov modelChip ${cls}" data-pick-model="${esc(a.id)}"
    aria-label="Change model for ${esc(a.name)}, currently ${label}" title="Change model for ${esc(a.name)}">${label} &#9662;</button>`;
}

async function pickModel(a) {
  if (!alive(a) || $(".modelDialog[open]")) return;
  const company = UI.company, url = "/api/agents/" + encodeURIComponent(a.id);
  const dialog = document.createElement("dialog");
  dialog.className = "outputDialog modelDialog";
  dialog.setAttribute("aria-labelledby", "modelTitle");
  dialog.innerHTML = `<form>
    <h3 id="modelTitle">Change model for ${esc(a.name)}</h3>
    <div class="modelCurrent" role="status">Loading available models...</div>
    <div class="modelChoices" role="radiogroup" aria-label="Available models"></div>
    <div class="hint">Applies from the next step or task. Work already in progress can finish.</div>
    <div role="alert"></div>
    <div class="row"><button type="button" class="btn">Cancel</button>
      <button type="submit" class="btn primary" disabled>Save model</button></div></form>`;
  document.body.appendChild(dialog);
  const form = dialog.querySelector("form"), cancel = form.querySelector("[type=button]");
  const save = form.querySelector("[type=submit]"), error = form.querySelector("[role=alert]");
  const choices = form.querySelector(".modelChoices"), current = form.querySelector(".modelCurrent");
  dialog.onclose = () => dialog.remove();
  dialog.onkeydown = (event) => event.stopPropagation();
  dialog.oncancel = (event) => { if (cancel.disabled) event.preventDefault(); };
  cancel.onclick = () => dialog.close();
  form.onsubmit = (event) => event.preventDefault();
  dialog.showModal();
  try {
    const data = await api("GET", url + "/models", undefined, company);
    if (!dialog.open || UI.company !== company) return dialog.close();
    current.innerHTML = `In use now &middot; <strong>${esc(data.current)}</strong>`;
    choices.innerHTML = data.choices.map((item) => `<label>
      <input type="radio" name="model" value="${esc(item.id)}" ${item.selected ? "checked" : ""}>
      <span><strong>${esc(item.label)}</strong><small>${esc(item.hint)}</small></span>
      ${item.selected ? '<span class="modelSaved">Current choice</span>' : ""}</label>`).join("");
    const initial = form.querySelector(":checked");
    (initial || form.querySelector("input"))?.focus();
    form.onchange = () => { save.disabled = form.querySelector(":checked") === initial; };
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (save.disabled) return;
      if (UI.company !== company || !alive(S.agents[a.id])) return dialog.close();
      const choice = form.querySelector(":checked").value;
      for (const field of form.elements) field.disabled = true;
      error.textContent = "";
      try {
        await post(url + "/model", { choice }, company);
        dialog.close();
        if (UI.company === company) toast(`Model saved for ${a.name}.`, "report");
      } catch (err) {
        error.textContent = err.message;
        for (const field of form.elements) field.disabled = false;
      }
    };
  } catch (err) {
    current.textContent = "";
    error.textContent = err.message;
  }
}
document.addEventListener("click", (event) => {
  const chip = event.target.closest("[data-pick-model]");
  if (!chip) return;
  event.stopPropagation();
  pickModel(S.agents[chip.dataset.pickModel]);
}, true);
function isPaidTier(n) { return PAID.has((S.config.tiers[n] || {}).provider); }
function brainMode() { const st = S.settings || {}; return st.brain_mode || (st.local_only ? "local" : "auto"); }
// What the agent actually runs on: the fallback/upgrade tier's model when one is in effect, not the hired tier's.
function brainLine(a, tier) {
  if (a.model_choice) return `Personal choice: ${esc(a.model_choice)}<br>Role default: ${esc(tier.label || a.tier)}`;
  const eff = a.effective_tier && S.config.tiers[a.effective_tier];
  if (!eff) return `${esc(tier.label || a.tier)} · ${esc(provName(provOf(a)))}:${esc(a.model)}${viaLine(provOf(a))}`;
  return `${esc(eff.label || a.effective_tier)} · ${esc(provName(eff.provider))}:${esc(eff.model)}${viaLine(eff.provider)}${effNote(a)}<br><span class="muted">Hired as ${esc(tier.label || a.tier)}</span>`;
}
function viaLine(p) { return viaLogin(p) ? `<br><span class="muted">Claude subscription via Claude Code (no API key)</span>` : ""; }
function effNote(a) {
  if (!a.effective_tier) return "";
  const by = standIn(a.effective_tier, a.tier), lbl = esc((S.config.tiers[a.effective_tier] || {}).label || a.effective_tier);
  return `<br><span class="fbnote ${by.cls === "upgrade" ? "up" : ""}">Running on ${by.what} ${lbl}${by.mode}</span>`;
}
// The Claude subscription's own 5-hour and weekly limits, as Claude Code last reported them, and Workforce's share.
const hhmm = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const dayHhmm = (t) => new Date(t * 1000).toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" });
// A time with its day when that isn't today: "Last reading 12:17 AM" doesn't say which night.
const whenText = (t, now) => (new Date(t * 1000).toDateString() === new Date(now * 1000).toDateString() ? hhmm : dayHhmm)(t);
// A plan window as it stands at `now`: once its reset time has passed its percentage is wrong, whether or not the server
// has said so yet (the meters are drawn again every minute, renderMeters).
const liveWin = (w, now) => (w && w.pct != null && w.resets_at && now < w.resets_at ? w : { ...w, pct: null });
function renderPlan(st, now = Date.now() / 1000) {
  const el = $("#planMeter"), p = st.claude_plan || {}, w = p.windows || {};
  const five = liveWin(w.five_hour, now), week = liveWin(w.seven_day, now), thr = st.claude_plan_local_pct || 0;
  const wf5 = five.workforce_tokens || 0, wf7 = week.workforce_tokens || 0;
  const reading = five.pct != null || week.pct != null;
  el.hidden = !reading && !wf7 && st.claude_via !== "login";
  if (el.hidden) return;
  const hot = (five.pct != null && five.pct >= (thr || 90)) ||
    (p.status === "rejected" && Object.values(w).some((win) => win?.resets_at > now));
  el.className = "stat meter plan" + (hot ? " alert" : "");
  el.innerHTML = (five.pct != null ? `Plan 5h <b>${Math.round(five.pct)}%</b> <span class="pm-x">(resets ${hhmm(five.resets_at)})</span>`
    : `Plan 5h <b>?</b>`) +
    (week.pct != null ? ` <span class="pm-x">· week ${Math.round(week.pct)}%</span>` : "") +
    ` <span class="pm-x">· Workforce ${fmtTok(wf5)}</span>` +
    (five.pct != null ? `<span class="mbar"><i style="width:${Math.min(100, five.pct)}%"></i></span>` : "");
  el.title = [
    "Your Claude subscription's usage limits, as Claude Code last reported them.",
    "The % covers everything on your Claude account: Workforce, Claude Code, claude.ai and other chats.",
    `Workforce's own staff used ${fmtTok(wf5)} tokens in this 5-hour window and ${fmtTok(wf7)} in the past week.`,
    five.pct != null ? `5-hour window: ${five.pct}% used, resets ${dayHhmm(five.resets_at)}.` : "5-hour window: no current reading (it updates whenever Workforce calls Claude Code).",
    week.pct != null ? `Weekly: ${week.pct}% used, resets ${dayHhmm(week.resets_at)}.` : "",
    p.seen_at ? `Last reading ${whenText(p.seen_at, now)}.` : "",
    thr ? `Workforce switches to Local at ${thr}% of the 5-hour limit.` : "Click to make Workforce switch to Local near the 5-hour limit.",
  ].filter(Boolean).join("\n");
}
// The ChatGPT plan's own 5-hour and weekly limits, as Codex last reported them (settings.gpt_plan). Shown while GPT can
// be used (gpt_plan.on) once there is a reading, or GPT ran today. Without a reading it says so in words: never a number.
// At the limit the words say so and when GPT is back: a phone has no tooltip. Red goes by the number that is shown.
function renderGptPlan(st, now = Date.now() / 1000) {
  const el = $("#gptPlanMeter"), p = st.gpt_plan || {}, w = p.windows || {};
  const five = liveWin(w.five_hour, now), week = liveWin(w.seven_day, now);
  const p5 = five.pct == null ? null : Math.round(five.pct), p7 = week.pct == null ? null : Math.round(week.pct);
  const line = p.pace ? Math.round(p.pace.line) : null, eased = !!p.pace?.eased;      // gpt_pace.py
  const reading = p5 != null || p7 != null, back = p.limited_until > now ? p.limited_until : 0;
  el.hidden = !p.on || (!reading && !p.seen_at && !back && !(st.gpt_usage || {}).tokens);
  if (el.hidden) return;
  el.className = "stat meter plan" + (back || p5 >= 90 || p7 >= 90 ? " alert" : "");
  el.innerHTML = (back ? `ChatGPT <b>limit reached</b> <span class="pm-x">(GPT is back around ${whenText(back, now)})</span>`
    : !reading ? `ChatGPT plan <span class="pm-x">${p.seen_at ? "no current reading" : "no reading yet"}</span>`
    : (p5 != null ? `ChatGPT 5h <b>${p5}%</b> <span class="pm-x">(resets ${hhmm(five.resets_at)})</span>` : `ChatGPT 5h <b>?</b>`) +
      (p7 != null ? ` <span class="pm-x">· week ${p7}%${line != null ? ` of ${line}% so far${eased ? ", eased off" : ""}` : ""}</span>` : "")) +
    (p5 != null ? `<span class="mbar"><i style="width:${p5}%"></i></span>` : "");
  el.title = [
    st.gpt_usage?.tokens ? `Workforce on ${st.gpt_usage.day} recorded ${st.gpt_usage.tokens.toLocaleString()} tokens including ${(st.gpt_usage.cached_input_tokens || 0).toLocaleString()} cached input tokens.` : "",
    "Your ChatGPT plan's usage limits, as Codex last reported them.",
    "The % is your account's Codex use: Workforce's GPT staff and anything else you run in Codex.",
    five.pct != null ? `5-hour window: ${five.pct}% used, resets ${dayHhmm(five.resets_at)}.` : "5-hour window: no current reading.",
    week.pct != null ? `Weekly: ${week.pct}% used, resets ${dayHhmm(week.resets_at)}.` : "Weekly: no current reading.",
    line != null ? `So the plan lasts the week, GPT may have used ${line}% by now.` + (eased ? " It's above that, so it's eased off: Claude does new work of GPT staff, and GPT covers for Claude only where a request would stand still. It comes back by itself." : "") : "",
    back ? `The plan's limit is reached: GPT is back around ${dayHhmm(back)}.` : "",
    p.seen_at ? `Last reading ${whenText(p.seen_at, now)}.` : "",
    "Updated every 10 minutes, and right after a GPT step or a hit limit.",
  ].filter(Boolean).join("\n");
}
// Both plan meters again, with no news from the server: a window's reset time or the limit's end may have passed.
function renderMeters() { if (S.settings) { renderPlan(S.settings); renderGptPlan(S.settings); } }
const ultraPending = new Set();
const ultraOn = () => (UI.companies || []).filter((c) => !c.archived && c.ultra).length;
async function ultraOffAll() {
  try {
    const r = await post("/api/ultra-off-all");
    UI.companies = r.companies; renderCompanies();
    toast(`Ultra is off in every business (${r.changed} had it on). Steps already running finish first.`, "report");
  } catch { /* api() already showed why */ }
}
function renderUltra() {
  const button = $("#ultraToggle"), reason = $("#ultraReason"), state = S.settings?.ultra;
  const available = !!UI.company && typeof state?.on === "boolean";
  button.hidden = !available;
  const on = available && state.on, resting = on && (state.resting || !!state.why);
  button.disabled = !available || ultraPending.has(UI.company);
  button.setAttribute("aria-pressed", String(on));
  button.classList.toggle("resting", !!resting);
  const label = on && state.auto ? "Ultra: auto" : "Ultra";
  button.textContent = resting ? label + (state.resting ? " (resting)" : " (inactive)") : on && !state.auto ? "Ultra on" : label;
  button.title = "Choose Off, Automatic or Always on for this business";
  button.setAttribute("aria-haspopup", "dialog");
  reason.hidden = !resting;
  reason.textContent = resting ? state.why || "Waiting for more capacity." : "";
}
$("#ultraToggle").onclick = async () => {
  const company = UI.company, state = S.settings?.ultra;
  if (!company || typeof state?.on !== "boolean" || ultraPending.has(company)) return;
  const dialog = document.createElement("dialog");
  dialog.id = "ultraChoice";
  dialog.setAttribute("aria-labelledby", "ultraTitle");
  dialog.innerHTML = `<form method="dialog">
    <h2 id="ultraTitle">Ultra for <span></span></h2>
    <p>Stronger models and more work in parallel can use many more tokens and cost more. Budgets and approvals still apply.</p>
    <label><input type="radio" name="mode" value="off"><span><b>Off</b>Use the usual models and pace.</span></label>
    <label><input type="radio" name="mode" value="auto"><span><b>Automatic (recommended)</b>Ease off when Claude usage is likely to run ahead of your plan. Resume when there is room.</span></label>
    <label><input type="radio" name="mode" value="on"><span><b>Always on</b>Use Ultra until a budget or plan limit intervenes.</span></label>
    ${ultraOn() ? `<button type="button" class="btn" value="alloff">Turn Ultra off in every business (${ultraOn()} on)</button>` : ""}
    <footer><button class="btn" value="cancel">Cancel</button><button class="btn primary" value="save">Save</button></footer>
  </form>`;
  $("[value=alloff]", dialog)?.addEventListener("click", () => dialog.close("alloff"));   // not a submit: Enter never does this
  $("h2 span", dialog).textContent = UI.companyMeta?.name || "this business";
  const initial = !state.on ? "off" : state.auto ? "auto" : "on";
  const choices = $("form", dialog).elements.mode;
  choices.value = initial;
  document.body.append(dialog);
  const closed = new Promise(resolve => dialog.addEventListener("close", resolve, {once:true}));
  dialog.showModal();
  $("input:checked", dialog).focus();
  await closed;
  const mode = choices.value;
  dialog.remove();
  if (dialog.returnValue === "alloff") return ultraOffAll();
  if (dialog.returnValue !== "save" || mode === initial || UI.company !== company) return;
  const options = mode === "auto" ? {ultra_auto:true} : {ultra:mode === "on"};
  const previous = S.settings.ultra;
  ultraPending.add(company);
  renderUltra();
  try {
    const result = await post("/api/settings", options, company);
    // An event may already have delivered a newer state while the POST was in flight.
    if (UI.company === company && S.settings.ultra === previous && typeof result?.ultra?.on === "boolean")
      S.settings.ultra = result.ultra;
  } catch { /* api reports failures. Keep the last confirmed state. */ }
  finally { ultraPending.delete(company); renderUltra(); refreshCompanies(); }
};
function renderSettings() {
  renderUltra();
  const st = S.settings, u = st.claude_usage || {}, budget = st.claude_daily_token_budget || 0;
  const tok = u.tokens || 0, pct = budget ? Math.min(100, (tok / budget) * 100) : 0;
  const mode = brainMode();
  const cloud = document.querySelector('#brainMode [data-mode="cloud"]');
  if (cloud) cloud.title = S.settings?.gpt_primary ? "Cloud: prefer GPT for cloud roles" : "Cloud: prefer Claude for cloud roles. GPT can cover if enabled in Settings.";
  document.querySelectorAll("#brainMode button").forEach((b) => { const on = b.dataset.mode === mode; b.classList.toggle("on", on); b.setAttribute("aria-checked", on ? "true" : "false"); });
  const over = budget && tok >= budget;
  $("#claudeMeter").className = "stat meter" + (over ? " alert" : "");
  $("#claudeMeter").innerHTML = `Claude today <b>${fmtTok(tok)}</b>${budget ? " / " + fmtTok(budget) : ""}${u.cost_usd ? ` · $${u.cost_usd.toFixed(2)}` : ""}` +
    (budget ? `<span class="mbar"><i style="width:${pct}%"></i></span>` : "");
  renderPlan(st);
  renderGptPlan(st);
  // compute hosts
  const mock = S.config.mock;
  const chips = (S.compute || []).map((h) => {
    const state = mock || h.up == null ? "unk" : h.up ? "up" : "down";
    const busy = mock ? "not checked (demo)" : h.up === false ? "offline" : `${h.inflight}/${h.max_concurrent} busy${h.queued ? ` (+${h.queued} queued)` : ""}`;
    const tip = [h.url, h.gpu && "GPU: " + h.gpu, h.vram_free_gb != null && `VRAM free: ${h.vram_free_gb} GB`,
      h.models && h.models.length && "Models: " + h.models.join(", "), h.served && `Served: ${h.served}`, h.error && "Error: " + h.error].filter(Boolean).join("\n");
    return `<span class="host ${state}" title="${esc(tip)}"><span class="hdot"></span>${esc(h.name)} · ${esc(h.kind)} · ${esc(busy)}</span>`;
  }).join("");
  // A graphics card shared by an Ollama and a ComfyUI: who holds it (local models or an image job) and who waits.
  const seen = new Set();
  const cards = mock ? "" : (S.compute || []).filter((h) => h.gpu_lease && !seen.has(h.gpu_group) && seen.add(h.gpu_group)).map((h) => {
    const l = h.gpu_lease, state = l.mode || l.switching ? "up" : "unk";
    const tip = `Ollama and ComfyUI share this graphics card, so they take turns.\nHolding it: ${l.holders.join(", ") || "nobody"}` +
      `\nWaiting: ${l.image_waiting} image job(s), ${l.llm_waiting} model request(s)`;
    return `<span class="host ${state}" title="${esc(tip)}"><span class="hdot"></span>GPU ${esc(l.group)} · ${esc(l.text)}</span>`;
  }).join("");
  // Reserve the GPUs for something outside Workforce (a benchmark, a game): local jobs wait, nothing is auto-started.
  const res = mock ? null : ((S.compute || []).find((h) => h.reserved) || {}).reserved;
  const resv = mock || !chips ? "" : res
    ? `<span class="host down" title="${esc(`Local model and image jobs wait until ${res.until_text}. Nothing is auto-started meanwhile.`)}"><span class="hdot"></span>GPU reserved · ${esc(res.why)} · until ${esc(res.until_text)}</span><button class="btn small" data-gpu-release>End reservation</button>`
    : `<button class="btn small" data-gpu-reserve title="Pause local model and image jobs for a while, to use the graphics card for something else">Reserve GPU…</button>`;
  const el = $("#computeStrip");
  const local = (S.compute || []).filter(h => h.resources);
  const stats = local[0]?.resources;
  const gpu = local.find(h => h.up && h.vram_free_gb != null);
  const memory = mock || !stats ? "" : [
    stats.ram_free != null && `RAM ${stats.ram_free} GB free`,
    gpu ? `Graphics ${gpu.vram_free_gb} GB free` :
      stats.graphics_used != null ? `Graphics ${stats.graphics_used} GB used by Ollama` :
      stats.graphics_total > 0 && `Graphics ${stats.graphics_total} GB total`,
    stats.disk_free != null && `Disk ${stats.disk_free} GB free`,
    stats.page_used != null && `Page file ${stats.page_used} GB used`,
    stats.wait
  ].filter(Boolean).map(t => `<span class="host ${t === stats.wait ? "down" : "unk"}">${esc(t)}</span>`).join("");
  const html = chips ? `<span class="section-h">Compute</span>${chips}${cards}${memory}${resv}` : "";
  if (el.dataset.h !== html) { el.innerHTML = html; el.dataset.h = html; el.hidden = !chips; }
}
// How full an agent's context window is (input tokens of its latest model call). Amber from 70%, red from 90%.
function ctxBar(a, inline) {
  if (!a.ctx_window || !a.ctx_tokens) return "";
  const p = Math.min(100, a.ctx_pct || 0), c = p >= 90 ? "var(--red)" : p >= 70 ? "var(--amber)" : "var(--slate)";
  const tip = `Context ${Math.round(p)}% full: ${a.ctx_tokens.toLocaleString()} of ${a.ctx_window.toLocaleString()} tokens`;
  return `<div class="bar ctx${inline ? " inl" : ""}" title="${tip}"><i style="width:${p}%;background:${c}"></i></div>`;
}
// Spend against a budget (theirs covers them and everyone below). Amber from 80%; red at 100%, when the team is paused.
const PERIOD_TXT = { day: "today", week: "this week", month: "this month", total: "in total" };
function budgetOf(a) {
  if (!a || !(a.token_budget || a.budget_cost_usd)) return null;
  const st = a.budget_state || {}, period = a.budget_period || "total";
  const parts = [];
  if (a.token_budget) parts.push((st.tokens || 0) / a.token_budget);
  if (a.budget_cost_usd) parts.push((st.cost || 0) / a.budget_cost_usd);
  const pct = 100 * Math.max(0, ...parts);
  const used = [a.token_budget ? `${fmtTok(st.tokens || 0)} of ${fmtTok(a.token_budget)} tokens` : "",
    a.budget_cost_usd ? `$${(st.cost || 0).toFixed(2)} of $${a.budget_cost_usd.toFixed(2)}` : ""].filter(Boolean).join(" · ");
  return { pct, period, used, tripped: !!st.tripped, text: `${used} ${PERIOD_TXT[period] || ""}` };
}
function budgetBar(a, inline) {
  const b = budgetOf(a);
  if (!b) return "";
  const p = Math.min(100, b.pct), c = b.tripped || p >= 100 ? "var(--red)" : p >= 80 ? "var(--amber)" : "var(--anthropic)";
  const tip = `Team budget: ${b.text} (${Math.round(b.pct)}%)${b.tripped ? ". Reached: the team is paused" : ". At 100% the team is paused"}`;
  return `<div class="bar bud${inline ? " inl" : ""}" title="${esc(tip)}"><i style="width:${p}%;background:${c}"></i></div>`;
}
function renderStats() {
  const as = Object.values(S.agents), live = as.filter(alive);
  const c = (f) => live.filter(f).length;
  const tok = as.reduce((s, a) => s + a.tokens_in + a.tokens_out, 0);
  const cost = as.reduce((s, a) => s + (a.cost_usd || 0), 0);
  const stuck = c((a) => a.stuck);
  const openQ = openQuestions().length;
  updateInboxCount();
  $("#stats").innerHTML = [
    `<span class="stat">Staff <b>${live.length}</b></span>`,
    `<span class="stat"><span class="dot s-thinking"></span>Working <b>${c((a) => a.status === "thinking" || a.status === "acting")}</b></span>`,
    `<span class="stat"><span class="dot s-waiting"></span>Waiting <b>${c((a) => a.status === "waiting" || a.status === "blocked")}</b></span>`,
    `<span class="stat ${stuck ? "alert" : ""}">Stuck <b>${stuck}</b></span>`,
    `<span class="stat" title="Listed under Former staff on the org chart">Fired <b>${formerStaff().length}</b></span>`,
    `<span class="stat">Tokens <b>${fmtTok(tok)}</b></span>`,
    cost ? `<span class="stat actualCost">Claude Code <b>$${cost.toFixed(2)}</b></span>` : "",
    goalChip(),
    openQ ? `<button class="stat alert qbubble" data-openq title="Show only the questions waiting for you">Questions for you <b>${openQ}</b></button>` : "",
  ].join("");
}
function leaders() { return Object.values(S.agents).filter((a) => alive(a) && a.kind === "leader"); }
function renderTargets() {
  const sel = $("#dirTarget"), cur = sel.value;
  const ls = leaders();
  const label = (a) => who(a);
  const rank = (a) => a.role_tag === "comms" ? 0 : a.parent_id ? 2 : 1;   // the Chief of Staff is the default
  const html = ls.sort((a, b) => rank(a) - rank(b) || a.hired_ts - b.hired_ts)
    .map((a) => `<option value="${a.id}">${esc(label(a))}</option>`).join("");
  if (sel.dataset.h !== html) { sel.innerHTML = html; sel.dataset.h = html; if (cur && ls.some((a) => a.id === cur)) sel.value = cur; }
  sendLabel();
}
// ---------------------------------------------------------------- right panel: questions and feed
// File paths in what agents write ("docs/PLAN.md", "art/cover/") become links that open a small menu (openFileMenu).
// A path has a folder in it and ends in an extension or a "/"; web addresses and "before/after" stay text, and so do
// C:\ paths, except those in the business's own folder (fullPaths).
const FP_EXT = /\.(?!(?:com|org|net|io|ca|uk|co|dev|shop)$)(?:[a-z][a-z0-9]{1,11}|[A-Z][A-Z0-9]{1,11}|7z|3mf|[ch])$/;
const FP_URL = /:\/\/|www\.|[?&][\w.-]+=|^\W*(?:[\p{L}\p{N}-]+\.)+\p{L}{2,}(?::\d+)?[/?#]/iu;
function pathIn(word, spaces) {
  const p = word.replace(/\\/g, "/").replace(/^\.\//, ""), segs = p.split("/").filter(Boolean), dir = p.endsWith("/"), last = segs[segs.length - 1] || "";
  if (/^[\p{L}\p{N}_-]+\.(?:md|markdown|rst|pdf|txt)$/iu.test(p)) return p;
  if (!(spaces ? /^(?:[\p{L}\p{N}_.&+~@ ()-]+\/)+[\p{L}\p{N}_.&+~@ ()-]*$/u : /^(?:[\p{L}\p{N}_.&+~@-]+\/)+[\p{L}\p{N}_.&+~@-]*$/u).test(p)) return null;
  if (segs.some((s) => /^[. ]+$/.test(s) || s.toLowerCase() === ".workforce")) return null;
  if (/@|^localhost$|^(?:\d+\.){3}\d+$|^(?:[\p{L}\p{N}-]+\.)+\p{L}{2,}$/iu.test(segs[0])) return null;   // an email or a web address
  return (dir ? segs[0].length > 1 && /\p{L}/u.test(p) : FP_EXT.test(last)) ? p : null;
}
// The text with link(shown, path) in place of each full path to something in `root`, the business's own folder. It shows
// the part after that folder. Between quotes or backticks a path may have spaces.
function fullPaths(text, root, link) {
  const base = String(root || "").replace(/[\\/]+$/, "");
  if (!/[\\/]./.test(base)) return text;
  const start = base.split(/[\\/]/).map((s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("[\\\\/]+"), flags = /^[a-z]:|^\\/i.test(base) ? "gi" : "g";
  const inside = (rest, spaces) => pathIn(rest, spaces) || (/^[^.\\/][^\\/]*$/.test(rest) && FP_EXT.test(rest) ? rest : null);
  return text
    .replace(new RegExp("([`\"])" + start + "[\\\\/]+([^`\"\\n<>|*?:]+)\\1", flags), (s, q, rest) => { const p = inside(rest, true); return p ? q + link(p, p) + q : s; })
    .replace(new RegExp("(?<![\\p{L}\\p{N}_:\\\\/.-])" + start + "[\\\\/]+([^\\s`\"'<>|*?()[\\]{},;“”‘’…—–]+)", flags + "u"), (s, rest) => {
      const b = rest.replace(/(?::\d+){0,2}[.:!?]{0,9}$/, ""), p = inside(b);
      return p ? link(p, p) + rest.slice(b.length) : s;
    });
}
// The text with link(shown, path) in place of each path.
function findPaths(text, link) {
  const word = (w) => { const b = w.replace(/(?::\d+){0,2}[.:!?]{0,9}$/, ""), p = pathIn(b); return p ? link(b, p) + w.slice(b.length) : w; };
  return text.replace(/`([^`\n]+)`|(?:[a-z]:[\\/]|\\\\|~[\\/])(?:[^\\/\n`"'<>|*?:]*[^\\/\s`"'<>|*?:][\\/])*[^\s`"'<>|*?]*|["'“‘(\[]+|[^\s`]+/gi, (s, code) => {
    if (code) {   // `art/My cover.png`: a whole path in backticks may have spaces
      const p = /^[^\s/\\]+[\\/].* /.test(code) && !/\.\w{1,5}\s/.test(code) && !FP_URL.test(code) && pathIn(code, true);
      return "`" + (p ? link(code, p) : findPaths(code, link)) + "`";
    }
    return /^(?:[a-z]:[\\/]|\\\\|~[\\/])/i.test(s) || FP_URL.test(s) ? s : s.replace(/[^"'<>|*()[\]{},;“”‘’…—–]+/g, word);
  });
}
// Escapes the text (fmt) with its paths as links into that business's files. The marks stand in for links meanwhile.
function linkPaths(text, biz = UI.company, fmt = esc) {
  const links = [], root = ((UI.companies || []).find((c) => c.id === biz) || {}).workspace_path;
  const mark = (shown, path) => "\uE000" + (links.push(
    `<a href="#" class="fp" role="button" data-fp="${esc(path)}" data-fpco="${esc(biz)}" title="Open it, show it in its folder or copy its path">${esc(shown)}</a>`) - 1) + "\uE001";
  const marked = findPaths(fullPaths(String(text ?? "").replace(/[\uE000\uE001]/g, ""), root, mark), mark);
  // Keep single-line fenced code literal even in messages that also use emphasis.
  const rendered = marked.split(/(?<!`)```([^`\n]+)```(?!`)/g)
    .map((part, i) => i % 2 ? `<code>${esc(part)}</code>` : fmt(part)).join("");
  return rendered.replace(/\uE000(\d+)\uE001/g, (m, n) => links[n]);
}
// A small, safe markdown renderer: the text is escaped first, then **bold**, *italic*, `code`, headings and lists.
function mdInline(t, biz) {
  return linkPaths(t, biz, (s) => esc(s).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/(^|[\s(])\*([^*\s][^*]*)\*(?=[\s).,;:!?]|$)/g, "$1<i>$2</i>"));
}
function md(text, biz) {
  const out = []; let list = null;
  const close = () => { if (list) { out.push(`</${list}>`); list = null; } };
  for (const raw of String(text || "").split("\n")) {
    const line = raw.replace(/\s+$/, ""), ul = line.match(/^\s*[-*•]\s+(.*)$/), ol = line.match(/^\s*(\d+)[.)]\s+(.*)$/), h = line.match(/^#{1,4}\s+(.*)$/);
    if (ul || ol) {
      const want = ul ? "ul" : "ol"; if (list !== want) { close(); out.push(ol && +ol[1] !== 1 ? `<ol start="${+ol[1]}">` : `<${want}>`); list = want; }
      out.push(`<li>${mdInline(ul ? ul[1] : ol[2], biz)}</li>`);
    } else if (!line.trim()) { close(); out.push(`<div class="gap"></div>`); }
    else { close(); out.push(h ? `<div class="mh">${mdInline(h[1], biz)}</div>` : `<div>${mdInline(line, biz)}</div>`); }
  }
  close();
  return out.join("");
}
// Selecting text to copy ends in a click: that click must not fold the row or redraw what's selected.
let held = false;      // a redraw was put off while text was selected: do it once the selection is gone
document.addEventListener("selectionchange", () => { if (held && window.getSelection().isCollapsed) { held = false; schedule(); } });
const selecting = (el) => { const s = window.getSelection(); return !!(s && !s.isCollapsed && el && el.contains(s.anchorNode)); };
// A pop-up's words: whole when they're short, else cut at a word. The bell keeps the full text.
const popText = (t) => { const s = plainText(t).replace(/\*\*/g, "").trim(); return s.length <= 420 ? s : s.slice(0, 400).replace(/\s+\S*$/, "") + "\u2026 Open the bell to read it all."; };
const firstLine = (t) => String(t || "").trim().split("\n").find((l) => l.trim()) || "";
// One-tap replies: the question's choices (read on the server: decisions.py), or a plain numbered list ("1. ..."), and
// phrases like Reply "approve all". A question with several decisions (q.multi) gets none: one tap would answer one and
// close them all. It's answered in the Inbox form, or by number when the form can't be built (q.ambiguous).
const BY_NUMBER = "Several decisions in one question. Answer by number (1A, 2B, 3: your own words), or by name if they have no numbers.";
function quickReplies(q) {
  if (q.multi) return [];
  const text = q.text;
  const opts = (q.choices || []).map((o) => ({ key: o.key, label: o.label, rec: o.recommended }));
  if (!opts.length) for (const l of String(text || "").split("\n")) {
    const m = l.match(/^\s*(?:[-*•]\s*)?(?:\*\*)?(?:option\s+)?([1-9])(?:\*\*)?\s*[).:—–-]\s*(?:\*\*)?\s*(.{2,})$/i);
    if (m && !opts.some((o) => o.key === m[1])) opts.push({ key: m[1], label: m[2].replace(/\*\*/g, "").trim(), rec: false });
  }
  const out = opts.length >= 2 ? opts.slice(0, 6).map((o) => ({ send: `${o.key}: ${o.label}`, text: `${o.key} · ${o.label.length > 160 ? o.label.slice(0, 158) + "…" : o.label}`, rec: o.rec })) : [];
  for (const m of String(text || "").matchAll(/\breply(?:\s+with)?\s+["“'`]?((?:approve|yes|no|go|ok|skip|stop|continue)[\w ]{0,24}?)["”'`]?(?=[.,;:!)]|$|\s+(?:to|if|for|and|or)\b)/gim))
    if (!out.some((o) => o.send.toLowerCase() === m[1].toLowerCase())) out.push({ send: m[1], text: m[1], rec: false });
  return out;
}
// ---------------------------------------------------------------- pictures on questions and reports
const imgUrl = (p, biz) => co("/api/file?path=" + encodeURIComponent(p), biz);
const baseName = (p) => String(p).split("/").pop();
// Before/after pairs: the ones the agent gave, plus files named x_before.png / x_after.png.
function imagePairs(images, pairs) {
  const out = (pairs || []).map((p) => [p[0], p[1]]), used = new Set(out.flat());
  for (const b of images || []) {
    const m = b.match(/^(.*)[_-]before(\.[^.]+)$/i);
    if (!m || used.has(b)) continue;
    const a = (images || []).find((x) => !used.has(x) && new RegExp("^" + m[1].replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "[_-]after\\" + m[2] + "$", "i").test(x));
    if (a) { out.push([b, a]); used.add(b); used.add(a); }
  }
  return { pairs: out, rest: (images || []).filter((x) => !used.has(x)) };
}
function gallery(images, pairs, big, biz = UI.company) {
  if (!(images && images.length) && !(pairs && pairs.length)) return "";
  const { pairs: pr, rest } = imagePairs(images, pairs);
  const order = [...pr.flat(), ...rest];
  const fig = (p, label) => `<button class="thumb" data-img="${order.indexOf(p)}" title="${esc(p)}"><img src="${esc(imgUrl(p, biz))}" loading="lazy" alt="${esc(baseName(p))}"><span>${label ? `<b>${label}</b> · ` : ""}${esc(baseName(p))}</span></button>`;
  return `<div class="gal${big ? " big" : ""}" data-gal="${esc(JSON.stringify(order))}" data-galco="${esc(biz)}">
    ${pr.map(([b, a]) => `<div class="pair">${fig(b, "Before")}${fig(a, "After")}</div>`).join("")}
    ${rest.length ? `<div class="strip">${rest.map((p) => fig(p)).join("")}</div>` : ""}</div>`;
}
// The picture viewer. A very tall picture (a screenshot of a page) opens at a readable width, scrolled to the top;
// any other fits the screen. A click or tap zooms in and back out; Ctrl+wheel, + and - zoom further; drag or scroll to move.
const LB = { list: [], i: 0 };
function lbMeasure() {
  const im = $("#lbImg"), st = $("#lbStage"), w = im.naturalWidth, h = im.naturalHeight;
  LB.fit = Math.min(st.offsetWidth / w, st.offsetHeight / h) * .999;
  const wide = Math.min(1, (st.offsetWidth - 16) / w), tall = h / w >= 2.5 && LB.fit < wide * .7;   // 16: the scrollbar
  LB.home = tall ? wide : LB.fit;                                      // how it opens
  LB.alt = tall ? (wide < .95 ? 1 : LB.fit) : LB.fit < .8 ? 1 : LB.fit * 2;   // what a click switches to
}
function lbZoom(s, x, y) {   // keeps the point at x, y (the middle, if not given) where it is
  const im = $("#lbImg"), st = $("#lbStage"), box = st.getBoundingClientRect(), was = im.getBoundingClientRect();
  if (!im.naturalWidth) return;
  x ??= box.left + box.width / 2; y ??= box.top + box.height / 2;
  const px = (x - was.left) / (was.width || 1), py = (y - was.top) / (was.height || 1);
  LB.s = Math.max(Math.min(LB.fit, LB.home, 1), Math.min(s, Math.max(8, LB.alt)));
  im.style.width = im.naturalWidth * LB.s + "px"; im.style.height = im.naturalHeight * LB.s + "px";
  const is = im.getBoundingClientRect();
  st.scrollLeft += is.left + px * is.width - x; st.scrollTop += is.top + py * is.height - y;
  im.classList.toggle("out", !lbAtHome() || LB.alt < LB.home);
}
const lbAtHome = () => Math.abs(LB.s / LB.home - 1) < .01;
function lbReset() { if ($("#lbImg").naturalWidth) { lbMeasure(); lbZoom(LB.home); $("#lbStage").scrollTo(0, 0); } }
$("#lbImg").addEventListener("load", lbReset);
new ResizeObserver(() => { if (!$("#lightbox").hidden && $("#lbImg").naturalWidth && LB.s) { const home = lbAtHome(); lbMeasure(); if (home) lbZoom(LB.home); } }).observe($("#lbStage"));
function showLightbox() {
  const p = LB.list[LB.i], url = imgUrl(p, LB.biz);
  $("#lightbox").classList.toggle("single", LB.list.length < 2);
  const acts = lbActs();
  if (acts) { const a = LB.arts && LB.arts[LB.i]; acts.hidden = !a; acts.innerHTML = a ? galActs(a, "lb") : ""; $("#lightbox").classList.toggle("acting", !!a); }
  if (LB.url === url) return;   // the same picture, just approved: keep the zoom
  LB.url = url; LB.s = 0;
  $("#lbCap").textContent = `${LB.names?.[LB.i] || baseName(p)}  ·  ${LB.i + 1} / ${LB.list.length}  ·  ${matchMedia("(hover: hover)").matches ? "click" : "tap"} to zoom`;
  $("#lbFile").innerHTML = `<code>${esc(p)}</code><span class="fpacts">${fileBtns(p, LB.biz)}<a class="btn small" href="${esc(url)}" target="_blank" rel="noopener">Open full size</a></span>`;
  $("#lbImg").src = url;
  fileInfo(p, LB.biz, $("#lbFile")).then((f) => { if (f.error && LB.url === url) $("#lbFile").textContent = f.error; });
}
function showSketch(button) {
  const d = document.createElement("dialog"), cell = button.closest(".iccell");
  d.className = "sketchBig";
  d.setAttribute("aria-label", cell.querySelector(".icname")?.textContent.trim() || "Sketch");
  d.innerHTML = `<p></p><form method="dialog"><button class="btn">Close</button></form>`;
  d.querySelector("p").textContent = d.getAttribute("aria-label");
  d.prepend(cell.querySelector(".icsketch").cloneNode(true));
  d.addEventListener("click", (e) => { if (e.target === d) d.close(); });
  d.addEventListener("close", () => { d.remove(); button.focus({ preventScroll: true }); });
  document.body.append(d);
  d.showModal();
}
function openLightbox(list, i, arts, biz = UI.company, names = null) {
  LB.names = names;      // what to call each picture, instead of its file name
  LB.list = list; LB.i = i; LB.biz = biz; LB.arts = arts || null;   // arts: gallery outputs, for Approve / Reject in the viewer
  const box = $("#lightbox");
  closeFileMenu();
  if (box.hidden) { LB.back = document.activeElement; box.hidden = false; history.pushState({ lightbox: 1 }, ""); }
  $("#lbStage").focus({ preventScroll: true });   // Page Down, Home and End scroll it
  showLightbox();
}
function closeLightbox(fromBack) {
  const box = $("#lightbox");
  if (box.hidden) return false;
  box.hidden = true; $("#lbImg").removeAttribute("src"); LB.url = null;
  if (LB.back && LB.back.isConnected && LB.back.matches("a,button")) LB.back.focus({ preventScroll: true });
  if (!fromBack && history.state && history.state.lightbox) history.back();
  return true;
}
const lbStep = (d) => { if (LB.list.length) { LB.i = (LB.i + d + LB.list.length) % LB.list.length; showLightbox(); } };
document.addEventListener("click", (e) => {
  // A click on an option's picture looks closer. The rest of the card still chooses it.
  const pic = e.target.closest(".icoption img, .icoption .icsketch")?.closest(".iccell")?.querySelector(".icbig");
  const th = pic || e.target.closest("[data-img],[data-sketchbig]"), gal = th && th.closest("[data-gal]");
  if (th && "sketchbig" in th.dataset) { e.preventDefault(); e.stopImmediatePropagation(); showSketch(th); return; }
  if (gal) { e.preventDefault(); e.stopImmediatePropagation(); openLightbox(JSON.parse(gal.dataset.gal), +th.dataset.img, null, gal.dataset.galco, JSON.parse(gal.dataset.galnames || "null")); return; }
  if (e.target.closest("[data-lbnav]")) { e.stopImmediatePropagation(); lbStep(+e.target.closest("[data-lbnav]").dataset.lbnav); return; }
  if (e.target.closest("#lbStage") && LB.moved) { e.stopImmediatePropagation(); return; }   // the end of a drag, not a click
  if (e.target.id === "lbImg") { e.stopImmediatePropagation(); lbZoom(lbAtHome() ? LB.alt : LB.home, e.clientX, e.clientY); return; }
  if (e.target.closest("[data-lbclose]") || e.target.id === "lightbox" || e.target.id === "lbStage") { e.stopImmediatePropagation(); closeLightbox(); }
}, true);
document.addEventListener("keydown", (e) => {
  if ($("#lightbox").hidden || $(".outputDialog[open]")) return;
  if (e.key === "Escape") { e.stopImmediatePropagation(); closeLightbox(); return; }
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === "ArrowLeft" || e.key === "ArrowRight") { e.preventDefault(); lbStep(e.key === "ArrowLeft" ? -1 : 1); }
  else if (e.key === "ArrowUp" || e.key === "ArrowDown") { e.preventDefault(); $("#lbStage").scrollBy(0, e.key === "ArrowUp" ? -90 : 90); }
  else if (e.key === "+" || e.key === "=") lbZoom(LB.s * 1.25); else if (e.key === "-") lbZoom(LB.s / 1.25); else if (e.key === "0") lbZoom(LB.home);
}, true);
$("#lbStage").addEventListener("wheel", (e) => { if (e.ctrlKey) { e.preventDefault(); lbZoom(LB.s * Math.exp(-e.deltaY * .002), e.clientX, e.clientY); } }, { passive: false });
$("#lbStage").addEventListener("pointerdown", (e) => { LB.moved = false; LB.drag = e.pointerType === "mouse" && e.button === 0 && e.target.id === "lbImg" ? { x: e.clientX, y: e.clientY } : null; });
$("#lbStage").addEventListener("pointermove", (e) => {   // drag with the mouse; fingers scroll by themselves
  const d = LB.drag; if (!d || !(e.buttons & 1)) return;
  const dx = e.clientX - d.x, dy = e.clientY - d.y;
  if (!LB.moved && Math.hypot(dx, dy) < 5) return;
  LB.moved = true; d.x = e.clientX; d.y = e.clientY; e.currentTarget.scrollBy(-dx, -dy);
});
{ let at = null;   // swipe on phones, unless that finger is scrolling the picture: sideways when zoomed in, or down a tall one
  document.addEventListener("touchstart", (e) => {
    const st = $("#lbStage"), zoomed = st.scrollWidth > st.clientWidth + 1 || (window.visualViewport && visualViewport.scale > 1.05);
    at = $("#lightbox").hidden || e.touches.length > 1 || zoomed ? null : [e.touches[0].clientX, e.touches[0].clientY];
  }, { passive: true });
  document.addEventListener("touchend", (e) => {
    if (!at) return;
    const dx = e.changedTouches[0].clientX - at[0], dy = e.changedTouches[0].clientY - at[1]; at = null;
    if (Math.abs(dx) > 40 && Math.abs(dx) > 1.5 * Math.abs(dy)) lbStep(dx < 0 ? 1 : -1);
  }, { passive: true }); }

// ---------------------------------------------------------------- a file named in text or shown in the viewer
// Each belongs to the business whose card it's on, which needn't be the one that's open.
const bizName = (biz) => ((UI.companies || []).find((c) => c.id === biz) || {}).name || "this business";
// {abs, dir}, or {error}. With `el`, its Copy path button gets the full path, so a tap copies at once (phones insist).
async function fileInfo(path, biz, el) {
  let r, d = {};
  try { r = await fetch(co("/api/files/abspath?path=" + encodeURIComponent(path), biz), { headers: coHeaders(biz) }); d = await r.json(); } catch {}
  if (!r || !r.ok) return { error: r && r.status === 404 ? `${path} isn't in ${bizName(biz)}'s files. It may have been moved, renamed or never written.` : d.detail || "Couldn't look that file up." };
  const b = el && [...el.querySelectorAll("[data-fpact='copy']")].find((x) => x.dataset.path === path && x.dataset.biz === (biz || ""));
  if (b) { b.dataset.abs = d.path; b.title = d.path; }
  return { abs: d.path, dir: d.dir ?? path.endsWith("/") };
}
const fileBtn = (act, label, path, biz) => `<button type="button" class="btn small" data-fpact="${act}" data-path="${esc(path)}" data-biz="${esc(biz)}">${label}</button>`;
const fileBtns = (path, biz) => (onThisPC() ? fileBtn("reveal", "Show in folder", path, biz) : "") + fileBtn("copy", "Copy path", path, biz);
const closeFileMenu = () => { const m = $("#fpMenu"); if (m) m.remove(); };
async function openFileMenu(a) {
  closeFileMenu();
  const path = a.dataset.fp, biz = a.dataset.fpco, r = a.getClientRects()[0] || a.getBoundingClientRect(), m = document.createElement("div");
  const place = () => {
    m.style.left = Math.max(8, Math.min(r.left, innerWidth - m.offsetWidth - 8)) + "px";
    m.style.top = Math.max(8, r.bottom + 6 + m.offsetHeight > innerHeight - 8 ? r.top - 6 - m.offsetHeight : r.bottom + 6) + "px";
  };
  m.id = "fpMenu"; m.setAttribute("role", "dialog"); m.setAttribute("aria-label", "File");
  m.innerHTML = `<b>${esc(path)}</b><span class="hint">Looking for it…</span>`;
  document.body.appendChild(m); place();
  const f = await fileInfo(path, biz);
  if (!m.isConnected) return;
  m.innerHTML = f.error ? `<span class="fpgone">${esc(f.error)}</span>`
    : `<b>${esc(baseName(path.replace(/\/+$/, "")))}</b><code>${esc(f.abs)}</code>
      <span class="fpacts">${fileBtn(f.dir ? "files" : "open", f.dir ? "Open in Files" : "Open", path, biz)}${fileBtns(path, biz)}</span>
      ${onThisPC() ? "" : `<span class="hint">"Show in folder" works on the PC running Workforce.</span>`}`;
  const copy = $("[data-fpact='copy']", m); if (copy) copy.dataset.abs = f.abs;
  place();
  const b = $("button", m); if (b) b.focus({ preventScroll: true });
}
// Shown in the app: a picture in the viewer, anything else in the preview window. Nothing is ever started.
function previewFile(path, biz) {
  if (isImage(path)) openLightbox([path], 0, null, biz);
  else galPreview({ path, kind: /\.pdf$/i.test(path) ? "pdf" : /\.html?$/i.test(path) ? "html" : isText(path) ? "text" : "other", agent_name: bizName(biz) }, biz);
}
async function fileAct(b) {
  const { fpact: act, path, biz } = b.dataset, label = b.dataset.label || (b.dataset.label = b.textContent);
  const say = (t) => { b.textContent = t; clearTimeout(b.sayT); b.sayT = setTimeout(() => { b.textContent = label; }, 2500); };   // toasts are behind the viewer
  if (act === "open") { closeFileMenu(); previewFile(path, biz); return; }
  if (act === "files") {
    closeFileMenu();
    if (!$("#qpanel").hidden) { if (history.state && history.state.qpanel) history.replaceState(null, ""); closeQPanel(true); }
    openHit({ kind: "file", id: path.replace(/\/+$/, ""), dir: true, company_id: biz }); return;
  }
  if (act === "reveal") { try { await post("/api/files/reveal", { path }, biz); say("Opened in File Explorer"); } catch (e) { say(e.message); } return; }
  const f = b.dataset.abs ? { abs: b.dataset.abs } : await fileInfo(path, biz);
  say(f.error || (await copyText(f.abs) ? "Copied" : `Couldn't copy: ${f.abs}`));
}
document.addEventListener("click", (e) => {
  if (!e.target.closest("#fpMenu")) closeFileMenu();
  const a = e.target.closest("[data-fp]"), b = e.target.closest("[data-fpact]");
  if (!a && !b) return;
  e.preventDefault(); e.stopImmediatePropagation();
  if (a) window.wfDocuments ? window.wfDocuments.link(a) : openFileMenu(a); else fileAct(b);
}, true);
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && $("#fpMenu")) { e.stopImmediatePropagation(); closeFileMenu(); } }, true);
for (const t of ["wheel", "touchmove"]) document.addEventListener(t, (e) => { if (!e.target.closest || !e.target.closest("#fpMenu")) closeFileMenu(); }, { passive: true });

// Plan approval: the plan a directive (or the newest brief written from it) carries, or null.
const PLAN_LABEL = { needed: "plan needed", pending: "plan waiting for you", changes: "plan being revised", approved: "plan approved", stopped: "stopped at plan" };
function planOf(d) {
  if (!d) return null;
  const cands = [d, ...Object.values(S.directives).filter((b) => b.origin_id === d.id).sort((a, b) => b.ts - a.ts)];
  const x = cands.find((c) => c.plan_state && c.plan_state !== "brief");
  return x ? { ...(x.plan || {}), state: x.plan_state, directive_id: x.id } : null;
}
function planBlock(p, withState) {
  const steps = (p.steps || []).map((s) => `<li>${linkPaths(s)}</li>`).join("");
  return `<div class="plan">${withState ? `<div class="pm">${esc(PLAN_LABEL[p.state] || p.state)}${p.version > 1 ? ` · version ${esc(p.version)}` : ""}${p.by ? ` · by ${esc(nameOf(p.by))}` : ""}</div>` : ""}
    ${steps ? `<ol>${steps}</ol>` : ""}${p.risks ? `<div class="pm"><b>Risks:</b> ${linkPaths(p.risks)}</div>` : ""}${p.cost_estimate ? `<div class="pm"><b>Cost:</b> ${linkPaths(p.cost_estimate)}</div>` : ""}${(p.roadmap || []).map((l) => `<div class="pm">${linkPaths(l)}</div>`).join("")}${p.note ? `<div class="pm"><b>Your note:</b> ${linkPaths(p.note)}</div>` : ""}</div>`;
}
// Asking back instead of answering ("Explain this", or your own question): the question stays open, and its card shows
// what you asked and what they explained.
function threadHtml(q, biz) {
  const t = q.thread || [];
  if (!t.length) return "";
  return `<div class="qthread">${t.map((m) => (m.by === "human" ? `<div class="qmsg you"><b>${m.note ? "You added" : "You asked"}</b><div class="qsaid">${linkPaths(m.text, biz)}</div></div>`
    : `<div class="qmsg"><b>${esc(m.who || nameOf(m.by))}</b><div class="md">${md(m.text, biz)}</div></div>`)).join("")}
    ${t[t.length - 1].by === "human" && !t[t.length - 1].note && (q.status || "open") === "open" ? `<div class="qwait">Waiting for their explanation. The question stays open.</div>` : ""}</div>`;
}
// Part of the redraw keys: a new message redraws the card. (The length alone stops changing once old messages drop off.)
const threadKey = (q) => { const t = q.thread || []; return (q.dismiss_effect || "") + (t.length ? `~${t.length}.${t[t.length - 1].ts}` : ""); };
// done(): runs once it's sent, e.g. to empty the box.
async function askBack(id, business, text, done) {
  try {
    const r = await post("/api/decisions/ask_back", { id, business: business || "", text });
    toast(r.paused ? `Asked ${r.asked}, who is paused: they'll explain once resumed.` : `Asked ${r.asked}. The question stays open.`, r.paused ? "alert" : "report");
    if (done) done();
  } catch { /* api() said why */ }
}
// Typed text that reads like a question ("wdym check topaz seats") isn't sent as an answer until you say it is one.
const questionText = (s) => s.replace(/^\s*B[):]\s*Change it:\s*/i, "");
const looksAsked = (s) => /^\s*(?:what|why|how|when|where|who|which)(?:['\u2019]?s)?\b|\?["')\]\s]*$|^\W*(?:wdym|huh|explain)\b|\b(?:(?:do ?n['’]?o?t|can['’]?t|cannot|did ?n['’]?o?t) (?:really |quite |even )?(?:understand|get (?:it|any of (?:this|these|it)|this|that|what|why|how)|follow(?! up)|know what)|not sure (?:what|why|how|which)|no idea|confus(?:ed|ing)|(?:can|could) you (?:please )?explain|makes? no sense|^\W*(?:i['’]?m |i am )?not following(?=\W*$)|(?:i['’]?m|i am) lost|no clue|need more (?:info|context|detail)|^\W*(?:(?:it|this|that)(?:['’]?s| is) )?(?:very |really |still )?unclear(?=\W*$)|(?:do|does)(?:n['’]?t| not) (?:even )?make (?:any )?sense|mean by)\b/i.test(questionText(s));
function askOrAnswer(text, ask, send, unsure = looksAsked(text)) {
  if (!unsure) { send(); return; }
  const m = $("#modal");
  m.innerHTML = `<div class="mbox askdlg" role="dialog" aria-modal="true" aria-labelledby="askT"><h3 id="askT" tabindex="-1">Is this your answer, or a question?</h3>
    <div class="qsaid">${esc(text.length > 300 ? text.slice(0, 299) + "…" : text)}</div>
    <div class="hint">An answer closes the request. A question keeps it open while you wait for a reply.</div>
    <div class="foot"><button type="button" class="btn" data-asksend>It's my answer</button><button type="button" class="btn" data-askthem>It's a question</button></div></div>`;
  m.classList.add("open");
  $("[data-asksend]", m).onclick = () => { closeModal(true); send(); };
  $("[data-askthem]", m).onclick = () => { closeModal(true); ask(); };
  $("#askT", m).focus({ preventScroll: true });
}
// The answer box on a question card and a plan card.
const answerRow = (q, hint) => `<div class="row"><textarea rows="1" placeholder="${esc(hint)}" data-qin="${esc(q.id)}" data-draft="q|${esc(UI.company)}|${esc(q.id)}|card"></textarea><button class="btn primary" data-answer="${esc(q.id)}">Answer</button><button class="btn" data-qask="${esc(q.id)}" title="Send what you typed as a question. This one stays open.">Ask</button><button class="btn" data-qexplain="${esc(q.id)}" title="Ask them to explain this in plain words. The question stays open.">Explain this</button></div>`;
// "Ask" and "Explain this" on those cards. The box is emptied only if it still holds what was asked.
function askCard(id, text) {
  askBack(id, UI.company, questionText(text), () => document.querySelectorAll(`[data-qin="${CSS.escape(id)}"]`).forEach((i) => { if (text && i.value.trim() === text) { i.value = ""; i.style.height = ""; } }));
}
// Redraw question cards and keep what you've typed, where the cursor is, and which ones you opened with "Show more".
function drawCards(el, html) {
  Drafts.pass();
  const cards = () => [...el.querySelectorAll(".q[data-qid]")].map((c) => [c.dataset.qid, $("[data-qin]", c), $("[data-more]", c)]);
  const was = new Map(cards().map(([id, i, more]) => [id, { v: i.value, h: i.style.height, focus: i === document.activeElement, at: i.selectionStart, end: i.selectionEnd,
    open: more && !more.previousElementSibling.classList.contains("clamp") }]));
  el.innerHTML = html;
  cards().forEach(([id, i, more]) => {
    const o = was.get(id); if (!o) return;
    i.value = o.v; i.style.height = o.h;
    if (o.open && more) { more.previousElementSibling.classList.remove("clamp"); more.textContent = "Show less"; }
    if (o.focus) { i.focus({ preventScroll: true }); i.setSelectionRange(o.at, o.end); }
  });
}
function revisionLabel(plan) {
  if (!(plan?.version > 1)) return "";
  return `<div class="revision"><strong>Revised plan &middot; Version ${esc(plan.version)}</strong>${plan.note ? `<div>You requested &ldquo;${esc(plan.note)}&rdquo;</div>` : ""}</div>`;
}
// What a roadmap change changes, one by one, for the card that asks for a Go (roadmaps.changes on the server).
const RM_OPS = { changed: "Changed", new: "Added", gone: "Removed", moved: "Moved" }, RM_FIRST = 8;
function roadmapChanges(q, biz) {
  const words = (parts, tag) => parts.map(([t, diff]) => diff ? `<${tag}>${esc(t)}</${tag}>` : esc(t)).join(" ");
  const row = (r) => `<li class="rmc ${esc(r.op)}"><span class="rmop">${esc(RM_OPS[r.op] || r.op)}</span>${r.op === "changed"
    ? `<div class="rmwas"><b>Before</b> ${words(r.was, "del")}</div><div class="rmnow"><b>After</b> ${words(r.now, "ins")}</div>`
    : `<div class="${r.op === "gone" ? "rmwas" : "rmnow"}">${r.head ? "<b>Section:</b> " : ""}${words(r.now.length ? r.now : r.was, "span")}</div>`}</li>`;
  const list = (rows) => {
    let section = null;
    return rows.map((r) => {
      const head = r.section && r.section !== section && !r.head ? `<li class="rmsec">${esc(r.section)}</li>` : "";
      section = r.section;
      return head + row(r);
    }).join("");
  };
  return (q.roadmap_changes || []).map((c) => {
    const fresh = c.rows.filter((r) => !r.seen), seen = c.rows.filter((r) => r.seen);
    const n = fresh.length + c.more, first = fresh.slice(0, RM_FIRST), later = fresh.slice(RM_FIRST);
    const open = `<a href="#" data-fp="${esc(c.path)}" data-fpco="${esc(biz || UI.company)}">${esc(c.path)}</a>`;
    return `<div class="rmdiff">${c.why ? `<div class="rmwhy"><b>Why:</b> ${linkPaths(c.why, biz)}</div>` : ""}
      <h4>${c.long ? "What changes" : `${n} ${seen.length ? "new " : ""}change${n === 1 ? "" : "s"} ${seen.length ? "since your last answer" : "to the version you approved"}`}</h4>
      ${c.long ? `<p>The file is too long to compare here. Open ${open} to read it.</p>` : `<ul>${list(first)}</ul>`}
      ${later.length ? `<details><summary>Show ${later.length} more</summary><ul>${list(later)}</ul></details>` : ""}
      ${seen.length ? `<details><summary>${seen.length} you've seen before, still waiting for your OK</summary><ul>${list(seen)}</ul></details>` : ""}
      ${c.more ? `<p>${c.more} more in ${open}.</p>` : ""}
      ${c.long ? "" : `<p class="muted">Dates, ticks, progress notes and small spelling fixes aren't listed.</p>`}</div>`;
  }).join("");
}
// The rest of a roadmap change's text, once its changes are listed: what the whole roadmap says, without the button labels.
const roadmapRest = (rest) => rest.replace(/^- Changed: .*\n?/, "").replace(/\n?A\) Go\r?\nB\) Change it: <your note>\r?\nC\) [^\n]*$/, "").trim();
const roadmapLabel = (q, key) => ({ A: q.roadmap_changes?.length ? "Approve these changes" : "Approve roadmap", B: "Request changes", C: q.roadmap_changes?.length ? "Keep the old version" : "Stop this work" })[key];
function planCard(q) {
  const d = S.directives[q.plan_for] || {}, cur = d.plan && d.plan.qid === q.id ? d.plan : null;
  // The steps come from the directive; an older card (or one seen before the directive arrived) reads its own text.
  const steps = cur ? cur.steps : String(q.text || "").split("\n").filter((l) => /^\s*-\s/.test(l)).map((l) => l.replace(/^\s*-\s*/, ""));
  const head = String(q.text || "").trim().split("\n")[0];
  return `<div class="q" data-qid="${esc(q.id)}">
    <div class="qh"><b class="who">${esc(nameOf(q.from_id))}</b><span class="muted"><span data-ago="${q.ts}">${ago(q.ts)}</span> ago</span>${exactDetails(q.id)}</div>
    <div class="qfirst">${linkPaths(planHeading(head))}</div>
    ${revisionLabel(cur)}
    ${planBlock({ steps, risks: cur ? cur.risks : "", cost_estimate: cur ? cur.cost_estimate : "", roadmap: cur && cur.roadmap })}
    ${roadmapChanges(q)}
    <div class="qr"><button class="btn small primary" data-qreply="${esc(q.id)}" data-send="A" title="Approve: work goes out">Approve plan</button><button class="btn small" data-planchange="${esc(q.id)}" title="Type what to change; the leader revises and sends it again">Request changes</button><button class="btn small" data-qreply="${esc(q.id)}" data-send="C" title="Close this directive">Stop request</button></div>
    ${threadHtml(q)}
    ${answerRow(q, "What should change? Or ask about it…")}${questionSkip(q)}</div>`;
}
function skipQuestion(business, name, asker, q, title) {
  if (!q.can_dismiss || !business) return;
  if (!confirm(`Skip this question from ${asker} in ${name}?\n\n${ibxShort(title, 120)}\n\n${q.dismiss_effect}\n\nAnything you typed will not be sent. The draft is cleared only after the skip succeeds.`)) return;
  return submitAnswer(business, q.id, async () => {
    await post("/api/decisions/dismiss", { id: q.id, business });
    const prefix = `q|${business}|${q.id}|`;
    for (const [key] of Drafts.entries()) if (key.startsWith(prefix)) Drafts.clear(key);
  }, "Question skipped.");
}

function questionSkip(q) {
  return q.can_dismiss ? `<div class="ibskip ibskipNew"><button type="button" class="linkbtn" data-qskip="${esc(q.id)}">Skip this question</button><span>${esc(q.dismiss_effect)}</span></div>` : "";
}

function qCard(q) {
  if (q.plan_for) return planCard(q);
  const lines = String(q.text || "").trim().split("\n"), i = lines.findIndex((l) => l.trim());
  const diff = q.roadmap_for ? roadmapChanges(q) : "", head = lines[i] || "";
  const rest = diff ? "" : lines.slice(i + 1).join("\n").trim();
  const long = rest.split("\n").length > 24 || rest.length > 1500;
  const qr = quickReplies(q);
  return `<div class="q" data-qid="${q.id}">
    <div class="qh"><b class="who">${esc(nameOf(q.from_id))}</b><span class="muted"><span data-ago="${q.ts}">${ago(q.ts)}</span> ago</span>${exactDetails(q.id)}</div>
    <div class="qfirst">${mdInline(head.replace(/^#+\s*/, ""))}</div>
    ${rest ? `<div class="qbody md${long ? " clamp" : ""}">${md(rest)}</div>${long ? `<button class="linkbtn" data-more="${q.id}">Show more</button>` : ""}` : ""}
    ${diff ? diff + `<details class="ibmore"><summary>The whole roadmap in short</summary><div class="qbody md">${md(roadmapRest(lines.slice(i + 1).join("\n").trim()))}</div></details>` : ""}
    ${(q.images || []).length ? `${q.approval ? `<div class="qappr">Look at ${q.images.length > 1 ? "these" : "this"} before you answer</div>` : ""}${gallery(q.images, q.pairs, q.approval)}` : ""}
    ${q.multi && q.ambiguous ? `<div class="hint">${BY_NUMBER}</div>` : q.multi ? `<div class="qr"><button class="btn small primary" data-mview="inbox" title="One row per item, recommended choices already picked">Answer all items in the Inbox</button></div>` : ""}
    ${qr.length ? `<div class="qr">${qr.map((o) => q.roadmap_for && /<your note>/.test(o.text) ? `<button class="btn small" data-planchange="${q.id}" title="Type what to change">Request changes</button>` : `<button class="btn small ${o.rec ? "primary" : ""}" data-qreply="${q.id}" data-send="${esc(o.send)}" title="Answer: ${esc(o.send)}">${esc(q.roadmap_for && roadmapLabel(q, o.send[0]) || o.text)}</button>`).join("")}</div>` : ""}
    ${threadHtml(q)}
    ${answerRow(q, "Your answer, or a question back…")}${questionSkip(q)}</div>`;
}
// A business you paused keeps its questions, and shows them when you resume it (decisions.py: held).
const questionsHeld = () => !!(UI.companies || []).find((c) => c.id === UI.company)?.paused;
const toYou = () => Object.values(S.questions).filter((q) => q.status === "open" && q.to_id === "human");
const openQuestions = () => (questionsHeld() ? [] : toYou().sort((a, b) => b.ts - a.ts || (a.id < b.id ? 1 : a.id > b.id ? -1 : 0)));
const heldLine = (n) => `Paused. ${n === 1 ? "1 question is" : `${n} questions are`} waiting for when you resume.`;
function renderQuestions() {
  const qs = openQuestions();
  const el = $("#questions"), held = questionsHeld() ? toYou().length : 0;
  $("#qsec").hidden = !qs.length && !held;
  $("#qcount").innerHTML = held ? "Questions for you" : `<span class="qn">${qs.length}</span> question${qs.length === 1 ? "" : "s"} for you`;
  renderQPanel(qs);
  const key = held + ":" + qs.map((q) => q.id + threadKey(q) + (S.directives[q.plan_for]?.plan?.version || "") + (q.roadmap_changes?.length ? JSON.stringify(q.roadmap_changes).length : "")).join(",");
  if (el.dataset.k === key) return;
  el.dataset.k = key;
  const restore = holdPlace(el, "[data-qid]", "qid");
  drawCards(el, held ? `<div class="hint">${heldLine(held)}</div>` : qs.map(qCard).join(""));
  restore();
}
// The questions-only panel, opened from the red "questions for you" bubble on any tab (and the phone's Talk badge).
function renderQPanel(qs = openQuestions()) {
  const box = $("#qpanel");
  if (box.hidden) return;
  const others = (UI.companies || []).filter((c) => c.id !== UI.company && !c.archived && c.questions)
    .sort((a,b) => (b.latest_question_ts || 0) - (a.latest_question_ts || 0));
  const more = others.reduce((n, c) => n + c.questions, 0);
  $("#qpTitle").textContent = qs.length ? `${qs.length} question${qs.length === 1 ? "" : "s"} for you` : "No questions for you";
  $("#qpOther").innerHTML = more ? `<button class="linkbtn" data-qpco="${esc(others[0].id)}">${more} more in ${others.length > 1 ? "other businesses" : esc(others[0].name)} →</button>` : "";
  const held = questionsHeld() ? toYou().length : 0;
  if (held) $("#qpTitle").textContent = "Questions for you";
  const list = $("#qpList"), key = qs.map((q) => q.id + threadKey(q)).join(",") || "-" + held;
  if (list.dataset.k === key) return;
  list.dataset.k = key;
  const restore = holdPlace(list, "[data-qid]", "qid");
  drawCards(list, qs.length ? qs.map(qCard).join("") : `<div class="empty">${held ? heldLine(held) : "All answered. Nothing is waiting on you here."}</div>`);
  restore();
}
function openQPanel() {
  const box = $("#qpanel");
  if (!box.hidden) return;
  box.hidden = false;
  $("#qpList").dataset.k = "";
  renderQPanel();
  history.pushState({ qpanel: 1 }, "");   // the phone's back button closes it
  const first = box.querySelector("[data-qin]"); if (first && matchMedia("(hover: hover)").matches) first.focus();
}
function closeQPanel(fromBack) {
  const box = $("#qpanel");
  if (box.hidden) return;
  box.hidden = true;
  if (!fromBack && history.state && history.state.qpanel) history.back();
}
window.addEventListener("popstate", () => { if (!closeLightbox(true)) closeQPanel(true); });
document.addEventListener("click", (e) => {
  if (e.target.closest("[data-openq]")) { e.preventDefault(); e.stopImmediatePropagation(); openQPanel(); return; }
  if (e.target.closest("#qpanel [data-mview]")) {   // to another view: hide the panel; mobile.js switches the view
    if (history.state && history.state.qpanel) history.replaceState(null, "");   // history.back() would land after the switch
    closeQPanel(true); return;
  }
  if (e.target.closest("[data-qpclose]") || e.target.id === "qpanel") { closeQPanel(); return; }
  const co = e.target.closest("[data-qpco]");
  if (co) { switchCompany(co.dataset.qpco); $("#qpList").dataset.k = ""; }
}, true);
// A feed line for a question you've answered (its "+ Save fact" saves the answer, not the question).
const answeredQ = (f) => { const q = f.kind === "question" && f.question_id && S.questions[f.question_id]; return q && q.status === "answered" && q.answered_by === "human" && q.answer ? q : null; };
const KIND_ICON = { directive: "➤", brief: "✎", report: "✓", question: "?", withdrawn: "↶", alert: "!", hr: "👤", system: "·", lesson: "★", briefing: "☰" };
function setFeedFilter(filter) {
  UI.feedFilter = filter;
  document.querySelectorAll("[data-ff]").forEach((button) => {
    const selected = button.dataset.ff === filter;
    button.classList.toggle("on", selected);
    button.setAttribute("aria-pressed", String(selected));
  });
}
function feedTime(ts) {
  const date = new Date(ts * 1000);
  const day = date.toDateString() === new Date().toDateString() ? "" : date.toLocaleDateString(undefined, {month: "short", day: "numeric"}) + " ";
  return esc(day + date.toLocaleTimeString(undefined, {hour: "2-digit", minute: "2-digit"}));
}
function workFinished(state, paused) {
  const requests = Object.values(state.directives);
  return !paused && requests.length > 0 && requests.every((d) => d.status === "closed") &&
    !Object.values(state.questions).some((q) => q.status === "open") &&
    Object.values(state.tasks).every((t) => ["done", "failed", "cancelled"].includes(t.status)) &&
    Object.values(state.agents).every((a) => a.status === "fired" || (!a.stuck && ["idle", "paused"].includes(a.status)));
}
function resolvedStall(f, agents) {
  if (f.kind !== "alert") return false;
  const id = f.stuck_id || /^ALERT: .*?\(([^,]+), .*?, tier [^)]+\) looks stuck:/.exec(f.text)?.[1];   // older alerts name them
  const agent = id && agents[id];
  return !!agent && (!agent.stuck || agent.status === "fired");
}
function renderFinishedWork() {
  const box = $("#finishedWork");
  if (!box) return;
  box.hidden = !workFinished(S, !$("#pausedBar").hidden);
  if (box.hidden) return;
  const report = S.feed.findLast((f) => f.kind === "report" && f.text?.trim());
  const details = box.querySelector("details");
  details.hidden = !report;
  if (!report || details.dataset.report === report.id) return;
  details.dataset.report = report.id;
  details.open = false;
  details.querySelector("summary").textContent = "Last report: " + firstLine(report.text);
  details.querySelector("div").innerHTML = linkPaths(report.text);
}
function renderFeed() {
  renderFinishedWork();
  const el = $("#feed");
  const F = { all: () => true, reports: (f) => ["directive", "brief", "report", "question", "withdrawn", "alert", "briefing", "system"].includes(f.kind), hr: (f) => f.kind === "hr" || f.kind === "alert" };
  const kept = new Set(questionsHeld() ? toYou().map((q) => q.id) : []);
  const items = S.feed.filter((f) => F[UI.feedFilter](f) && !(f.kind === "question" && kept.has(f.question_id))).slice(-250).reverse();
  const latest = UI.feedFilter === "reports" ? S.feed.findLast((f) => f.kind === "briefing") : null;
  if (latest) {
    const index = items.indexOf(latest);
    if (index >= 0) items.splice(index, 1);
    items.unshift(latest);
  }
  const gone = (f) => f.kind === "question" && f.question_id && (S.questions[f.question_id] || {}).status === "cancelled";
  const resolved = new Set(items.filter((f) => resolvedStall(f, S.agents)));
  const plansKey = Object.values(S.directives).map((x) => x.plan_state || "").join("");
  const key = UI.feedFilter + items.length + ":" + latest?.id + ":" + items[latest ? 1 : 0]?.id + ":" + items.filter(gone).length + ":" + items.filter(answeredQ).length + ":" + plansKey + ":" + [...resolved].map((f) => f.id).join(",");
  if (el.dataset.k === key) return;
  if (selecting(el)) { held = true; return; }
  const back = (el.dataset.k || "").startsWith(UI.feedFilter) ? holdPlace(el, ".fi", "fi") : () => {};
  el.dataset.k = key;
  const label = { resolved: "Resolved", directive: "You", brief: "Brief", report: "Report", question: "Question", withdrawn: "Withdrawn", alert: "Alert", hr: "HR", system: "System", lesson: "Lesson", briefing: "Briefing" };
  const open = UI.feedOpen || (UI.feedOpen = new Set());
  const nb = items.find((f) => f.kind === "briefing");      // the newest briefing is shown whole
  if (nb && UI.lastBrief !== nb.id) { open.delete(UI.lastBrief); open.add(UI.lastBrief = nb.id); }
  el.innerHTML = items.length ? items.map((f) => {
    const who = f === latest ? "Latest briefing" : f.kind === "directive" ? "you" : f.kind === "briefing" ? "Briefing" : f.from_id && f.from_id !== "human" ? nameOf(f.from_id) : "";
    const d = f.directive_id && S.directives[f.directive_id];
    const pics = (f.images || []).length;
    const summary = plainText(f.text);
    const more = summary !== f.text || f === latest || pics || String(f.text || "").trim().includes("\n") || String(f.text || "").length > 90 || String(answeredQ(f)?.answer || "").trim().includes("\n");
    const kind = resolved.has(f) ? "resolved" : f.kind;
    return `<div class="fi ${kind}${f === latest ? " latest" : ""}${open.has(f.id) ? " open" : ""}" data-fi="${f.id}" title="${label[kind] || kind}${more ? " · click to expand" : ""}">
      <div class="fl"><span class="ic k" aria-label="${label[kind] || kind}">${kind === "resolved" ? "&#10003;" : KIND_ICON[kind] || "·"}</span><span class="tm">${f === latest ? `<span data-ago="${Number(f.ts)}">${ago(f.ts)}</span> ago` : feedTime(f.ts)}</span>${who ? `<b class="fw">${esc(who)}</b>` : ""}<span class="f1">${mdInline(firstLine(summary).replace(/^#+\s*/, ""))}</span>${d ? `<span class="badge">${d.status === "closed" ? "✓" : "open"}</span>${(() => { const p = f.kind === "directive" && planOf(d); return p ? `<span class="badge${p.state === "pending" ? " plan-wait" : ""}" title="Plan approval">${esc(PLAN_LABEL[p.state] || p.state)}</span>` : ""; })()}<button class="chip dtchip" data-dtree="${esc(d.id)}" title="Show every task done for this directive">tasks</button>` : ""}${gone(f) ? `<span class="badge" title="${esc(S.questions[f.question_id].withdraw_reason || "")}">withdrawn</span>` : ""}${pics ? `<span class="badge" title="${pics} image${pics > 1 ? "s" : ""}: click to see">🖼 ${pics}</span>` : ""}${f.lesson_id ? `<button class="chip" data-lhist="${esc(f.lesson_id)}" title="Open this lesson's history: compare versions or revert it">history</button>` : ""}<button class="chip brainadd" data-brainfeed="${esc(f.id)}" title="${answeredQ(f) ? "Save your answer" : "Save this"} as a shared fact every agent reads">+ Save fact</button>${more ? `<button class="linkbtn fmore" aria-expanded="${open.has(f.id)}">${open.has(f.id) ? "Show less" : "Show all"}</button>` : ""}</div>
      ${answeredQ(f) ? `<div class="fans"><b>You answered:</b> ${esc(firstLine(answeredQ(f).answer))}</div>` : ""}
      ${more ? `<div class="ft"><div class="md">${readable(f.text, "", md)}</div>${answeredQ(f) && String(answeredQ(f).answer).trim().includes("\n") ? `<div class="fans"><b>Your whole answer:</b><div class="md">${md(answeredQ(f).answer)}</div></div>` : ""}<button class="linkbtn" data-fcopy="${esc(f.id)}">Copy</button>${gallery(f.images, f.pairs)}${f === latest ? `<div class="briefLinks"><button class="btn small" data-mview="gallery">View outputs</button><button class="btn small" data-mview="tasks">Check tasks</button></div>` : ""}</div>` : ""}</div>`;
  }).join("") : `<div class="empty">${UI.feedFilter === "hr" ? "No staff changes or alerts yet." : Object.keys(S.directives).length ? "Your team's updates will appear here." : "Start with one goal in the box above. Select the approval option to review a plan before work starts."}</div>`;
  back();
}
// Before a list is redrawn: remember the row at the top of what you're reading. Call the result afterwards to put that
// row back in the same spot, so new rows above it don't push it away. At the very top it stays at the top.
function visibleInList(row, el) {
  const rect = row.getBoundingClientRect();
  let top = 0, bottom = innerHeight;
  for (let node = el; node; node = node.parentElement) {
    if (getComputedStyle(node).overflowY === "visible") continue;
    const bounds = node.getBoundingClientRect();
    top = Math.max(top, bounds.top);
    bottom = Math.min(bottom, bounds.bottom);
  }
  return rect.bottom > top && rect.top < bottom && bottom > top;
}
function holdPlace(el, rows, id) {
  let box = el;      // what scrolls: the list itself, or the panel around it (phone layout)
  while (box && !(box.scrollTop > 0)) box = box.parentElement;
  const active = document.activeElement.closest(rows);
  const focused = active && el.contains(active) && visibleInList(active, el) ? active : null;
  if (!box && focused) {
    box = el;
    while (box && !/(auto|scroll)/.test(getComputedStyle(box).overflowY)) box = box.parentElement;
  }
  if (!box) return () => {};
  const top = box.getBoundingClientRect().top;
  const row = focused || [...el.querySelectorAll(rows)].find((x) => x.getBoundingClientRect().bottom > top);
  if (!row) return () => {};
  const company = row.dataset.ibco, key = row.dataset[id], was = row.getBoundingClientRect().top;
  return () => {
    const now = [...el.querySelectorAll(rows)].find((x) => x.dataset[id] === key && x.dataset.ibco === company);
    if (now) box.scrollTop += now.getBoundingClientRect().top - was;
  };
}

// ---------------------------------------------------------------- improvement plans (pip.py)
function pipBadge(a) {
  const p = a && a.pip;
  if (!p) return "";
  const res = Array.isArray(p.results) ? p.results : [];
  const won = res.filter((r) => r && r.ok).length;
  const tip = p.status === "failed" ? `Failed their improvement plan (${won} of ${res.length} test tasks succeeded)` : `On an improvement plan: ${won} of ${res.length} test tasks passed so far, ${p.until_tasks || 3} in all`;
  return `<span class="pipb ${p.status === "failed" ? "failed" : ""}" title="${esc(tip)}">PIP</span>`;
}
function pipBlock(a) {
  const p = a && a.pip;
  if (!p) return "";
  const res = Array.isArray(p.results) ? p.results : [];
  const goals = Array.isArray(p.goals) ? p.goals : [];
  const won = res.filter((r) => r && r.ok).length;
  const head = p.status === "failed" ? `<b style="color:var(--red)">Failed</b> · ${won} of ${res.length} test tasks succeeded` : `Active · test tasks ${res.length} of ${p.until_tasks || 3} done, ${won} succeeded`;
  return `<div><div class="section-h">Improvement plan</div><div class="box" style="margin-top:6px">${head}
Started ${p.started_ts ? clock(p.started_ts) : "—"}: ${esc(p.reason || "")}
${goals.length ? "Goals:\n" + goals.map((g) => "• " + esc(g)).join("\n") : ""}${res.length ? "\nTest tasks: " + res.map((r) => `${r.ok ? "✓" : "✗"} ${esc((S.tasks[r.task_id] || {}).title || r.task_id || "")}`).join(" · ") : ""}${p.suggestion ? "\nSuggested: " + esc(p.suggestion) : ""}</div></div>`;
}

// ---------------------------------------------------------------- render: org chart
// The worker this person assists, when they're on the chart beside them (same leader).
const mateOf = (a) => { const m = a.helps ? S.agents[a.helps] : null; return m && alive(m) && m.parent_id === a.parent_id ? m : null; };
function card(a) {
  const t = S.tasks[a.current_task_id] || (a.kind === "leader" ? Object.values(S.tasks).find((x) => x.assignee_id === a.id && ["in_progress", "queued", "blocked"].includes(x.status)) : null);
  const n = kids(a.id).filter((k) => k.role_tag !== "temp").length;
  const collapsed = UI.collapsed.has(a.id);
  const m = S.metrics.agents[a.id] || {};
  const dep = a.kind === "leader" ? S.metrics.departments.find((d) => d.id === a.id) : null;
  const cc = colorFor(a, m);
  const comms = a.role_tag === "comms";
  const temps = kids(a.id).filter((k) => k.role_tag === "temp");
  return `<div class="card cb s-${a.status} ${a.kind} ${comms ? "comms" : ""} ${a.stuck ? "stuck" : ""} ${UI.sel === a.id ? "sel" : ""}" data-agent="${a.id}" style="--cc:${cc}">
    <div class="r1"><span class="dot" title="${a.status}"></span>${comms ? `<span class="cicon" title="Chief of Staff: your communications office">📣</span>` : ""}<span class="nm">${esc(a.name)}</span>
      ${pipBadge(a)}${tierChip(a)}</div>
    <div class="ttl" title="${esc(a.specialty)}">${esc(titled(a) ? (a.specialty || a.title).split(/[.\n]/)[0].slice(0, 70) : a.title)}${a.kind === "leader" ? " · " + n + " report" + (n === 1 ? "" : "s") : ""}</div>
    ${mateOf(a) ? `<div class="assists" title="assists ${esc(mateOf(a).name)}">assists ${esc(mateOf(a).name)}</div>` : ""}
    <div class="act">${esc(a.status === "paused" ? "⏸ Paused" : plainText(a.activity))}</div>
    ${t ? `<div class="tk">▸ ${esc(t.title)}</div>` : ""}
    ${temps.length ? `<div class="tk temps" title="Temporary staff for wide research, let go when it's done">🔎 ${temps.map((k) => `<span data-agent="${esc(k.id)}">${esc(k.name)}</span>`).join(", ")}</div>` : ""}
    ${a.kind === "worker" && a.progress != null ? `<div class="bar"><i style="width:${a.progress}%"></i></div>` : ""}
    ${ctxBar(a)}
    ${budgetBar(a)}
    ${a.stuck ? `<div class="stuckmsg">⚠ ${esc(a.stuck_plain || a.stuck_reason)}</div>` : ""}
    ${dep ? `<div class="teamSummary">${dep.headcount} staff &middot; ${dep.open} open task${dep.open === 1 ? "" : "s"}${dep.stuck ? ` &middot; <b class="red">${dep.stuck} stuck</b>` : ""}</div>` : ""}
    ${kpiRow(m)}
    ${dep ? rollup(dep) : ""}
    <div class="meta"><span>${a.kind === "leader" ? a.turns + " turns" : a.steps + " steps"}</span>${a.ctx_tokens ? `<span title="Context now: the tokens its latest model call sent (each step re-sends it)">ctx ${fmtTok(a.ctx_tokens)}</span>` : ""}<span title="Total tokens used since hired, not context. Never a reason to restart or fire.">${fmtTok(a.tokens_in + a.tokens_out)} used</span>
      <span>✓${a.tasks_done}${a.tasks_failed ? " ✗" + a.tasks_failed : ""}</span><span class="ago" data-ago="${a.last_activity_ts}">${ago(a.last_activity_ts)}</span></div>
    ${n ? `<button class="collapse" data-collapse="${a.id}">${collapsed ? "▸ " + n + " hidden" : "▾"}</button>` : ""}
  </div>`;
}
// "Head of Marketing", "Marketing Lead" and "Chief Marketing Officer" all run Marketing.
function deptName(title) {
  const t = String(title || "").trim();
  const name = t.replace(/^chief (.+) officer$/i, "$1").replace(/^(?:(?:vp|vice president|head|director|manager|lead|chief) of|lead|head) (?:the )?/i, "")
    .replace(/ (?:team lead|lead|leader|director|manager|head|supervisor|coordinator)$/i, "").trim();
  return name || t;
}
const deptSize = (id) => kids(id).filter((k) => k.role_tag !== "temp").reduce((n, k) => n + 1 + deptSize(k.id), 0);
const deptBox = (name, what, n, inside) => `<section class="dept"><h4>${esc(name)} <span>${what} · ${n} ${n === 1 ? "person" : "people"}</span></h4>${inside}</section>`;
function branch(a) {
  // Assistants hang under the worker they help, not beside them under the leader.
  if (a.kind !== "leader") {
    const helpers = UI.hideWorkers ? [] : Object.values(S.agents).filter((x) => alive(x) && mateOf(x) === a).sort((x, y) => x.hired_ts - y.hired_ts);
    return `<li>${card(a)}${helpers.length ? `<ul>${helpers.map(branch).join("")}</ul>` : ""}</li>`;
  }
  let ks = kids(a.id).filter((k) => k.role_tag !== "temp");   // shown as one line on the leader's card
  if (UI.hideWorkers) ks = ks.filter((k) => k.kind === "leader");
  // Each leader below the top runs a department (or a team inside one). Workers right under the top are the core team.
  const core = a.parent_id || a.kind !== "leader" ? [] : ks.filter((k) => k.kind !== "leader");
  const rows = ks.filter((k) => !core.includes(k) && !mateOf(k)).map(branch);
  if (core.length) rows.push(`<li>${deptBox("Core team", `reports to ${esc(a.name)}`, core.length, `<ul>${core.filter((k) => !mateOf(k)).map(branch).join("")}</ul>`)}</li>`);
  const inner = !UI.collapsed.has(a.id) && rows.length ? `<ul>${rows.join("")}</ul>` : "";
  if (!a.parent_id) return `<li>${card(a)}${inner}</li>`;
  return `<li>${deptBox(deptName(a.title), S.agents[a.parent_id]?.parent_id ? "team" : "department", 1 + deptSize(a.id), card(a) + inner)}</li>`;
}
function renderOrg() {
  const el = $("#view-org");
  const tops = Object.values(S.agents).filter((a) => alive(a) && !a.parent_id)
    .sort((a, b) => (b.role_tag === "comms") - (a.role_tag === "comms") || a.hired_ts - b.hired_ts);
  const unassigned = Object.values(S.tasks).filter((t) => t.status === "pending" && !t.assignee_id && !t.fanout_of);
  const fired = formerStaff().sort((a, b) => b.fired_ts - a.fired_ts);
  const banner = unassigned.length ? `<div class="banner">⚠ ${unassigned.length} unassigned task(s) waiting for a manager to reassign: ${unassigned.map((t) => esc(t.title)).join(", ")}</div>` : "";
  const html = banner + legend() + (tops.length ? (() => {
      const staff = tops.filter((a) => a.role_tag === "comms"), rest = tops.filter((a) => a.role_tag !== "comms" && !mateOf(a));
      const tree = rest.length ? `<ul class="tree">${rest.map(branch).join("")}</ul>` : "";
      return `<div class="orgfit" id="orgFit">${staff.length ? `<div class="toprow"><div class="staffcol">${staff.map(card).join("")}<div class="stafflink">→ briefs the CEO</div></div>${tree}</div>` : tree}</div>`;
    })() : `<div class="empty">No one hired yet.</div>`) +
    (fired.length ? `<details class="alumni" ${UI.alumniOpen ? "open" : ""}><summary>Former staff (${fired.length})</summary><div class="list">${fired.map((a) =>
      `<div class="alum" data-agent="${a.id}"><b>${esc(a.name)}</b><span>${esc(a.title)} · ${esc(a.tier)}</span><span>fired by ${esc(nameOf(a.fired_by))}: ${esc(a.fire_reason)}</span>
      ${a.replaced_by ? `<span>→ ${esc(nameOf(a.replaced_by))}</span>` : ""}</div>`).join("")}</div></details>` : "");
  if (el.dataset.h !== html) { el.innerHTML = html; el.dataset.h = html; fitOrg(); }
}

// ---------------------------------------------------------------- org chart: zoom and pan
// Zoom: "Fit" (default) shrinks a wide chart to the space beside the right panel (down to 30%); − / + / mouse wheel /
// trackpad or touch pinch set a zoom of your own, 30%–200%, kept around the point under the mouse or fingers. Clicking
// the % shows 100%. Pan: drag empty space (or use the scrollbars; one finger on a phone). The choice is remembered.
const ORG_ZMIN = 0.3, ORG_ZMAX = 2;
function orgZoomPref() { const v = localStorage.getItem("wf.orgZoom"); return v && v !== "fit" ? Math.min(ORG_ZMAX, Math.max(ORG_ZMIN, +v || 1)) : "fit"; }
function orgZoomNow() { const b = $("#orgFit"); return b ? +(b.style.zoom || 1) : 1; }
function fitOrg() {
  const box = $("#orgFit"), view = $("#view-org"), pref = orgZoomPref();
  if (box && view && !view.hidden) {
    let z = pref;
    if (pref === "fit") {
      box.style.zoom = 1;
      const avail = view.clientWidth - 32, need = box.scrollWidth;
      z = need > avail && avail > 0 ? Math.max(ORG_ZMIN, avail / need) : 1;
    }
    box.style.zoom = (+z).toFixed(3);
  }
  const pct = $("#orgZoomPct"); if (pct) pct.textContent = Math.round(orgZoomNow() * 100) + "%";
  const fb = $("#orgZoomFit"); if (fb) fb.classList.toggle("on", pref === "fit");
}
// Set a zoom and keep the chart point under (cx, cy) — view coordinates — in place.
function setOrgZoom(z, cx, cy) {
  const box = $("#orgFit"), view = $("#view-org"); if (!box || !view) return;
  z = Math.min(ORG_ZMAX, Math.max(ORG_ZMIN, z));
  const old = orgZoomNow();
  if (cx == null) { cx = view.clientWidth / 2; cy = view.clientHeight / 2; }
  const px = (view.scrollLeft + cx) / old, py = (view.scrollTop + cy) / old;
  localStorage.setItem("wf.orgZoom", z.toFixed(3));
  fitOrg();
  view.scrollLeft = px * z - cx; view.scrollTop = py * z - cy;
}
// Refit when the space changes: window resize, the right panel widened, or the org tab shown again.
new ResizeObserver(() => { clearTimeout(UI.fitT); UI.fitT = setTimeout(fitOrg, 80); }).observe($("#view-org"));
(() => {
  const view = $("#view-org");
  view.addEventListener("wheel", (e) => {          // the mouse wheel zooms (also trackpad pinch); Shift+wheel scrolls instead
    if (e.shiftKey || !$("#orgFit")) return;
    e.preventDefault();
    const r = view.getBoundingClientRect();
    const dy = e.deltaMode === 1 ? e.deltaY * 33 : e.deltaMode === 2 ? e.deltaY * 400 : e.deltaY;   // lines/pages -> pixels
    setOrgZoom(orgZoomNow() * Math.exp(-Math.max(-300, Math.min(300, dy)) * 0.0025), e.clientX - r.left, e.clientY - r.top);
  }, { passive: false });
  let drag = null;                                  // drag empty space to pan; a short click still clicks
  view.addEventListener("mousedown", (e) => {
    if (e.button !== 0 || e.target.closest(".card, button, a, input, select, textarea, summary, .alum, .banner")) return;
    drag = { x: e.clientX, y: e.clientY, l: view.scrollLeft, t: view.scrollTop, moved: false };
  });
  window.addEventListener("mousemove", (e) => {
    if (!drag) return;
    const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
    if (!drag.moved && Math.hypot(dx, dy) < 4) return;
    drag.moved = true; view.classList.add("panning");
    view.scrollLeft = drag.l - dx; view.scrollTop = drag.t - dy;
    e.preventDefault();
  });
  window.addEventListener("mouseup", () => { drag = null; view.classList.remove("panning"); });
  let pinch = null;                                 // two-finger pinch on a phone or touch screen
  const dist = (t) => Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY);
  view.addEventListener("touchstart", (e) => {
    if (e.touches.length !== 2 || !$("#orgFit")) return;
    const r = view.getBoundingClientRect();
    pinch = { d: dist(e.touches), z: orgZoomNow(), cx: (e.touches[0].clientX + e.touches[1].clientX) / 2 - r.left,
              cy: (e.touches[0].clientY + e.touches[1].clientY) / 2 - r.top };
  }, { passive: true });
  view.addEventListener("touchmove", (e) => {
    if (!pinch || e.touches.length !== 2) return;
    e.preventDefault();
    setOrgZoom(pinch.z * dist(e.touches) / pinch.d, pinch.cx, pinch.cy);
  }, { passive: false });
  view.addEventListener("touchend", (e) => { if (e.touches.length < 2) pinch = null; });
})();

// ---------------------------------------------------------------- render: tasks
// "For your request: ..." on an open task card: the directive (and the boss's words it came from) and the chain of
// assignments from it down to this task.
function taskChain(t) {
  const d = t.directive_id && S.directives[t.directive_id];
  const up = [];
  for (let p = S.tasks[t.parent_task_id], n = 0; p && n < 12; p = S.tasks[p.parent_task_id], n++) up.unshift(p);
  if (!d && !up.length) return "";
  const origin = d && d.origin_id && S.directives[d.origin_id];
  const short = (text) => {
    const x = plainText(text);
    return esc(x.length > 90 ? x.slice(0, 90) + "…" : x);
  };
  const steps = up.map((p) => `${short(p.title)} <span class="muted">(${esc(p.assignee_id ? nameOf(p.assignee_id) : "nobody")})</span>`);
  return `<div class="tchain">${d ? `<div>For your request: <a href="#" data-dtree="${esc(origin ? origin.id : d.id)}">${short(origin ? origin.text : d.text)}</a>${origin ? ` <span class="muted">(brief: ${short(d.text)})</span>` : ""}</div>` : ""}
    ${steps.length ? `<div class="muted">Via: ${steps.join(" › ")} › <b>this task</b></div>` : ""}</div>`;
}
// Definition-of-done checks on a task card: each check and whether it passed at the last finish.
function describeCheck(c) {
  if ("exists" in c) return `${c.exists} exists`;
  if ("glob" in c) return `at least ${c.min} file(s) match ${c.glob}`;
  if ("image_min" in c) return `image(s) ${c.image_min} are at least ${c.w}x${c.h}`;
  if ("pdf_pages_min" in c) return `${c.pdf_pages_min} has at least ${c.n} pages`;
  if ("text_contains" in c) return `${c.text_contains} contains "${String(c.text).slice(0, 80)}"`;
  return JSON.stringify(c);
}
function doneChecks(t, full) {
  const cs = t.done_checks || [];
  const rs = t.check_results || [];
  const guard = rs.filter((r) => r.guardrail && !r.ok);       // output guardrail findings (see guardrails.py)
  if (!cs.length && !guard.length) return "";
  const passed = rs.slice(0, cs.length).filter((r) => r.ok).length;
  const sum = !cs.length ? "" : rs.length ? `Done checks: ${passed}/${cs.length} passed` : `Done checks: ${cs.length} not run yet`;
  const gsum = guard.length ? `<span class="gwarn" title="Risky words in customer-facing files it wrote">⚠ ${guard.length} guardrail finding${guard.length > 1 ? "s" : ""}</span>` : "";
  const sent = (t.bounces || 0) + (t.guard_bounced ? 1 : 0);
  const head = `<div class="tm dchk">${[sum, gsum].filter(Boolean).join(" · ")}${sent ? ` · sent back ${sent}×` : ""}</div>`;
  if (!full) return head;
  const grows = guard.map((r) => `<li class="bad"><span class="ic">⚠</span> ${esc(r.label)} <span class="muted">(${esc(r.detail)})</span></li>`).join("");
  return head + `<ul class="dchecks">${grows}${cs.map((c, i) => {
    const r = rs[i];
    const st = !r ? "wait" : r.skipped ? "skip" : r.ok ? "ok" : "bad";
    const ic = { wait: "○", skip: "–", ok: "✓", bad: "✗" }[st];
    return `<li class="${st}"><span class="ic">${ic}</span> ${esc(r ? r.label : describeCheck(c))}${r && r.detail && (!r.ok || r.skipped) ? ` <span class="muted">(${esc(r.detail)})</span>` : ""}</li>`;
  }).join("")}</ul>`;
}
// Wide research (research_many): a parent card shows "research 7/12"; opened, its rows and a link to the table.
function fanoutKids(t) { return Object.values(S.tasks).filter((x) => x.fanout_of === t.id); }
function fanoutChip(t) {
  if (!t.fanout || !t.fanout.items) return "";
  const ks = fanoutKids(t), shut = ks.filter((x) => !["pending", "queued", "in_progress", "blocked"].includes(x.status));
  const bad = ks.filter((x) => ["failed", "cancelled"].includes(x.status)).length;
  return `<span class="chip fan" title="Wide research: items finished of all items">research ${shut.length}/${ks.length}${bad ? ` · ${bad} failed` : ""}</span>`;
}
function fanoutDetail(t) {
  if (!t.fanout || !t.fanout.items) return "";
  const f = t.fanout, ic = { done: "✓", failed: "✗", cancelled: "–", in_progress: "▸", queued: "…", blocked: "⏸", pending: "○" };
  const ks = fanoutKids(t).sort((a, b) => ((f.rows || {})[a.id] || 0) - ((f.rows || {})[b.id] || 0));
  const link = t.status === "done" || t.status === "failed"
    ? `<div class="fanfile">Table: <a href="#" data-openpath="${esc(f.path)}">${esc(f.path)}</a> · <a href="#" data-openpath="${esc(f.csv)}">${esc(f.csv)}</a></div>` : "";
  return `<div class="tm">${esc(displayModel(f.tier))} · ${esc(f.max_parallel)} at a time · columns: ${esc((f.columns || []).join(", "))}</div>${link}
    <ul class="fanrows">${ks.map((x) => `<li class="${esc(x.status)}"><span class="ic">${ic[x.status] || "○"}</span> ${esc(x.fanout_item)}${x.assignee_id ? ` <span class="muted">(${esc(nameOf(x.assignee_id))})</span>` : ""}</li>`).join("")}</ul>`;
}
function taskBody(t) {
  const brief = `<b>Brief</b>\n${readable(t.instructions)}`;
  const result = t.result ? `<b>${t.status === "done" ? "What they delivered" : "Result"}</b><div class="md">${readable(t.result, "", (text) => md(text, UI.company))}</div>` : "";
  const notes = t.handoff_notes ? `<b>Handoff notes</b>\n${readable(t.handoff_notes)}` : "";
  return (t.status === "done" ? [result, notes, brief] : [brief, result, notes]).filter(Boolean).map((section) => `<div>${section}</div>`).join("");
}
function taskNext(t) {
  return ({
    in_progress: "Work in progress", pending: "Waiting to start", queued: "In line to start",
    blocked: t.infra || t.waiting_for ? "Blocked" : "Blocked · Check the brief and latest result",
    failed: "Failed · Check the result before retrying", cancelled: "Cancelled · Work stopped",
    done: "Finished · Open details to review the result"
  })[t.status] || t.status;
}
function renderTasks() {
  const cols = [
    ["In progress", ["in_progress"]], ["Blocked", ["blocked"]],
    ["Waiting to start", ["pending", "queued"]], ["Finished", ["done"]],
    ["Failed or canceled", ["failed", "cancelled"]]
  ];
  const ts = Object.values(S.tasks).filter((t) => !t.fanout_of).sort((a, b) => b.updated_ts - a.updated_ts);
  const html = `<div class="board">${cols.map(([name, st]) => {
    const list = ts.filter((t) => st.includes(t.status));
    if (!list.length && st[0] !== "in_progress") return "";
    return `<div class="col"><h4>${name}<span>${list.length}</span></h4>${!list.length ? `<div class="hint">No tasks in progress.</div>` : ""}${list.slice(0, 80).map((t) => `
      <div class="tcard ${t.status}" data-task="${t.id}"><button type="button" class="tt" aria-expanded="${UI.openTask === t.id}">${esc(plainText(t.title))} ${fanoutChip(t)}<span class="simpleOnly taskNext">${esc(t.assignee_id ? nameOf(t.assignee_id) : t.fanout?.items ? "Research team" : "Unassigned")} · ${esc(taskNext(t))}</span><span class="simpleOnly detailLink">${UI.openTask === t.id ? "Hide details" : "Show details"}</span></button>
      <div class="tm taskMeta">${st.length > 1 ? `<span class="badge">${esc(t.status)}</span> ` : ""}${esc(nameOf(t.assigned_by))} → ${esc(t.assignee_id ? nameOf(t.assignee_id) : t.fanout && t.fanout.items ? "wide research" : "nobody")} · ${ago(t.updated_ts)} ago${t.attempts.length > 1 ? " · attempt " + t.attempts.length : ""}</div>
      ${t.status === "blocked" && t.infra ? `<div class="tm blk">Waiting on ${esc(t.infra)}: retries automatically</div>` : ""}
      ${t.status === "blocked" && t.waiting_for ? `<div class="tm blk">Parked, waiting for ${esc(t.waiting_for)}</div>` : ""}
      ${doneChecks(t, UI.openTask === t.id)}
      ${UI.openTask === t.id ? `<div class="tx">${taskBody(t)}</div>${taskChain(t)}${fanoutDetail(t)}
        ${["pending", "queued", "in_progress", "blocked"].includes(t.status) ? `<div><button class="btn small danger" data-cancel="${t.id}">Cancel task</button></div>` : ""}` : ""}
      </div>`).join("")}</div>`;
  }).join("")}</div>`;
  const el = $("#view-tasks");
  if (!el) return;
  const all = routinesBlock() + html;
  if (el.dataset.h !== all) { el.innerHTML = all; el.dataset.h = all; }
}

// ---------------------------------------------------------------- routines: recurring tasks
const when = (ts) => {
  if (!ts) return "—";
  const d = new Date(ts * 1000), today = new Date().toDateString() === d.toDateString();
  return (today ? "" : d.toLocaleDateString([], { weekday: "short" }) + " ") + d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
};
function routinesBlock() {
  const rs = [...(S.routines || [])].sort((a, b) => (a.next_ts || 0) - (b.next_ts || 0));
  const rows = rs.map((r) => {
    const last = r.last_task_id && S.tasks[r.last_task_id];
    return `<tr class="${r.enabled ? "" : "off"}"><td><b>${esc(r.title)}</b><div class="muted" title="${esc(r.brief)}">${esc(r.brief.slice(0, 90))}${r.brief.length > 90 ? "…" : ""}</div></td>
      <td>${esc(nameOf(r.assignee_id))}<div class="muted">from ${esc(nameOf(r.created_by))}</div></td>
      <td>${esc(r.schedule)}</td>
      <td>${!r.enabled ? "off" : r.schedule === "manual" ? "on demand" : when(r.next_ts)}${r.webhook ? `<div class="muted" title="${r.hook_queue ? "Calls while a run is open wait in line" : "Calls while a run is open are skipped"}">webhook on${r.hook_runs ? ` · ${r.hook_runs} call${r.hook_runs > 1 ? "s" : ""}` : ""}${r.hook_queue ? " · queues" : ""}</div>` : ""}</td>
      <td>${r.last_run_ts ? ago(r.last_run_ts) + " ago" : "never"}${last ? `<div class="muted" data-task="${last.id}">${esc(last.status.replace("_", " "))}</div>` : ""}</td>
      <td class="ra"><label class="cb" title="On: runs on schedule"><input type="checkbox" data-rt-toggle="${r.id}" ${r.enabled ? "checked" : ""}> on</label>
        <button class="btn small" data-rt="run" data-id="${r.id}" title="Give the task out now">Run now</button>
        ${r.webhook ? `<button class="btn small" data-rt="hookmenu" data-id="${r.id}" title="New URL, queueing, or turn the webhook off">Webhook…</button>`
          : `<button class="btn small" data-rt="hook" data-id="${r.id}" title="Let another service (Etsy, Zapier, a form) start this routine by calling a secret URL">Enable webhook</button>`}
        <button class="btn small danger" data-rt="del" data-id="${r.id}" title="Delete this routine">×</button></td></tr>`;
  }).join("");
  return `<div class="routines${rs.length ? "" : " noRoutines"}"><div class="rhead"><h4>Routines <span class="muted">recurring tasks</span></h4>
    <span><button class="btn small" data-rt="inbox" title="Turn emails to a mailbox into tasks; replies only go out when you approve them">Email inbox</button>
    <button class="btn small" data-rt="add">+ Add routine</button></span></div>
    ${rs.length ? `<table><thead><tr><th>Task</th><th>Who</th><th>Schedule</th><th>Next</th><th>Last run</th><th></th></tr></thead><tbody>${rows}</tbody></table>`
      : `<div class="muted">None yet. A routine gives someone the same task on a schedule: a daily summary, a weekly check. Leaders set them up too.</div>`}</div>`;
}
function addRoutine() {
  const people = Object.values(S.agents).filter((a) => alive(a) && a.role_tag !== "comms").sort((a, b) => a.hired_ts - b.hired_ts);
  form({ title: "Add a routine", submit: "Add routine", fields: [
    { type: "info", text: "On the schedule, they get a fresh task with this brief. A run is skipped while the last one is still open." },
    { name: "title", label: "Task title", placeholder: "e.g. Daily sales summary" },
    { name: "assignee_id", type: "select", label: "Who does it", options: people.map((a) => ({ value: a.id, label: who(a) })) },
    { name: "schedule", label: "When (24-hour, this computer's time; \"manual\" = only Run now or a webhook)", value: "daily 09:00", placeholder: "daily 09:00 · weekdays 08:30 · weekly mon 10:00 · every 4 hours · manual" },
    { name: "brief", type: "textarea", label: "Brief", placeholder: "What to do each time, and where to put the result." }],
    onSubmit: (v) => post("/api/routines", v) });
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-rt]"); if (!b) return;
  const id = b.dataset.id;
  if (b.dataset.rt === "add") addRoutine();
  else if (b.dataset.rt === "run") post(`/api/routines/${id}/run`).then(() => toast("Routine task given out", "report")).catch(() => {});
  else if (b.dataset.rt === "del" && confirm("Delete this routine? Tasks it already gave out stay.")) api("DELETE", `/api/routines/${id}`).catch(() => {});
  else if (b.dataset.rt === "hook") post(`/api/routines/${id}/webhook`).then(showHook).catch(() => {});
  else if (b.dataset.rt === "hookmenu") hookMenu(id);
  else if (b.dataset.rt === "inbox") inboxForm();
});
// Webhooks: the URL (with its secret token) is shown once, right after it's made. Only a hash is kept.
function showHook(d) {
  const base = location.origin + d.path, url = base + "?token=" + encodeURIComponent(d.token);
  const m = $("#modal");
  m.innerHTML = `<div class="mbox"><h3>Webhook for “${esc(d.routine.title)}”</h3>
    <div class="hint">Copy it now: this is the only time the full URL is shown. Anyone with it can start this routine, so keep it private. Lost it? Make a new one (the old one stops working).</div>
    <label>Webhook URL (POST)<input readonly value="${esc(url)}" onclick="this.select()"></label>
    <div class="hint">Services that can set headers: POST to ${esc(base)} with the header ${esc(d.header)} set to the part after <code>token=</code>, so the token stays out of URLs. The body (JSON, a form, or text, up to 64 KB) is added to the brief as outside data. Other services can only reach this PC if Workforce is reachable from the internet (see docs/security.md).</div>
    <div class="foot"><button type="button" class="btn" data-close>Done</button><button type="button" class="btn primary" data-hookcopy>Copy URL</button></div></div>`;
  m.classList.add("open");
  $("[data-hookcopy]", m).onclick = async () => toast(await copyText(url) ? "Webhook URL copied" : "Couldn't copy: select the URL and copy it", "report");
}
function hookMenu(id) {
  const r = (S.routines || []).find((x) => x.id === id); if (!r) return;
  form({ title: `Webhook for “${r.title}”`, submit: "Save", fields: [
    { type: "info", text: `On${r.hook_last_ts ? `, last called ${ago(r.hook_last_ts)} ago` : ", not called yet"}. The URL was shown once when it was made.` },
    { name: "queue", type: "checkbox", label: "Queue calls that arrive while the last run is still open (otherwise they're skipped)", value: r.hook_queue },
    { name: "action", type: "select", label: "Also", value: "", options: [{ value: "", label: "Nothing else" },
      { value: "new", label: "Make a new URL (the old one stops working)" }, { value: "off", label: "Turn the webhook off" }] }],
    onSubmit: async (v) => {
      if (!!v.queue !== !!r.hook_queue) await api("PATCH", `/api/routines/${id}`, { hook_queue: v.queue });
      if (v.action === "off") await api("DELETE", `/api/routines/${id}/webhook`);
      if (v.action === "new") setTimeout(() => post(`/api/routines/${id}/webhook`).then(showHook).catch(() => {}), 0);
    } });
}
// The watched email inbox: settings here, passwords only in secrets.env.
async function inboxForm() {
  let d; try { d = await api("GET", "/api/inbox"); } catch { return; }
  const i = d.imap || {}, s = d.smtp || {}, st = d.status || {};
  const people = Object.values(S.agents).filter(alive).sort((a, b) => a.hired_ts - b.hired_ts);
  const state = d.watching ? `Watching ${i.user} / ${i.folder || "INBOX"} every 2 minutes${st.last_poll_ts ? `, last checked ${ago(st.last_poll_ts)} ago` : ""}${st.errors ? `. Failing: ${st.last_error}` : ""}.`
    : "Off. It starts when the server, user and password are set.";
  form({ title: "Email inbox", submit: "Save", fields: [
    { type: "info", text: `${state} New unread mail becomes a task (marked read once the task exists). Replies are never sent automatically: you approve each one in Questions.` },
    { name: "host", label: "IMAP server (blank turns it off)", value: i.host || "", placeholder: "imap.gmail.com" },
    { name: "port", label: "IMAP port (SSL)", value: i.port || 993 },
    { name: "user", label: "Mailbox user", value: i.user || "", placeholder: "shop@example.com" },
    { name: "folder", label: "Folder", value: i.folder || "INBOX" },
    { name: "handler_id", type: "select", label: "Who handles mail", value: i.handler_id || "", options: [{ value: "", label: "Chief of Staff (default)" }, ...people.map((a) => ({ value: a.id, label: who(a) }))] },
    { name: "imap_password", type: "password", label: d.imap_password_set ? "Password: set (type to replace)" : `Password (saved only in secrets.env as ${d.imap_secret})`, value: "", placeholder: "an app password is best" },
    { type: "info", text: `Sending replies (optional). Without it, approved replies are saved to outbox/ for you to send. If SMTP uses the same user, the IMAP password is used; otherwise put ${d.smtp_secret} in secrets.env or type it below.` },
    { name: "smtp_host", label: "SMTP server (blank = save to outbox/)", value: s.host || "", placeholder: "smtp.gmail.com" },
    { name: "smtp_port", label: "SMTP port", value: s.port || 465 },
    { name: "smtp_security", type: "select", label: "SMTP security", value: s.security || "ssl", options: [{ value: "ssl", label: "SSL (port 465)" }, { value: "starttls", label: "STARTTLS (port 587)" }] },
    { name: "smtp_user", label: "SMTP user", value: s.user || "" },
    { name: "smtp_from", label: "From address (blank = SMTP user)", value: s.from_addr || "" },
    { name: "smtp_password", type: "password", label: d.smtp_password_set ? "SMTP password: set (type to replace)" : "SMTP password (optional)", value: "" }],
    onSubmit: async (v) => {
      const r = await post("/api/inbox", { imap: { host: v.host, port: v.port, user: v.user, folder: v.folder, handler_id: v.handler_id },
        smtp: { host: v.smtp_host, port: v.smtp_port, security: v.smtp_security, user: v.smtp_user, from_addr: v.smtp_from },
        imap_password: v.imap_password || null, smtp_password: v.smtp_password || null });
      toast(r.watching ? "Inbox saved: checking every 2 minutes" : "Inbox saved (off until the server, user and password are set)", "report");
    } });
}
document.addEventListener("change", (e) => {
  const c = e.target.closest && e.target.closest("[data-rt-toggle]");
  if (c) api("PATCH", `/api/routines/${c.dataset.rtToggle}`, { enabled: c.checked }).catch(() => {});
});

// ---------------------------------------------------------------- render: files
const isText = (f) => !/\.(png|jpe?g|webp|gif|bmp|ico|pdf|zip|gz|7z|rar|exe|dll|bin|mp3|wav|ogg|mp4|mov|webm|safetensors|ckpt|pt|onnx)$/i.test(f);
const isImage = (f) => /\.(png|jpe?g|webp|gif|bmp)$/i.test(f);
const onThisPC = () => ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);
const fmtSize = (n) => n == null ? "" : n > 1024 ** 3 ? (n / 1024 ** 3).toFixed(1) + " GB" : n > 1024 ** 2 ? (n / 1024 ** 2).toFixed(1) + " MB" : n > 1024 ? (n / 1024).toFixed(1) + " KB" : n + " B";
const filePath = (path) => path.replaceAll("\\", "/").replace(/^\.\//, "");
const parentOf = (p) => filePath(p).split("/").slice(0, -1).join("/") || ".";
// Edits that aren't saved yet outlive a restart too. One that came back counts as changed: what it began from isn't kept.
const fileDrafts = new (class extends Map {
  delete(key) { Drafts.clear("file|" + key); return super.delete(key); }
})();
Drafts.loaded(() => Drafts.entries().forEach(([k, v]) => {
  const key = k.startsWith("file|") && k.slice(5);
  if (!key || fileDrafts.has(key)) return;
  try { const { text, mtime } = JSON.parse(v); fileDrafts.set(key, { original: null, text, mtime }); } catch {}
}));
const draftKey = (path, biz = UI.company) => JSON.stringify([biz, filePath(path)]);
const fileTime = (rows, path) => rows.find((i) => !i.dir && filePath(i.path) === filePath(path))?.mtime;
window.addEventListener("beforeunload", (event) => {
  if ([...fileDrafts].some(([k, d]) => d.text !== d.original && !Drafts.get("file|" + k))) {        // couldn't be kept
    event.preventDefault();
    event.returnValue = true;
  }
});
function fileMarkdown(text, biz) {
  const blocks = [];
  let lines = [], fence = "", literal = false;
  const flush = (raw) => {
    if (lines.length) blocks.push(raw ? `<pre>${esc(lines.join("\n"))}</pre>` : md(lines.join("\n"), biz));
    lines = [];
  };
  for (const line of text.split(/\r?\n/)) {
    if (fence) {
      if (line.trim().startsWith(fence) && !line.trim().slice(fence.length).trim()) { flush(true); fence = ""; }
      else lines.push(line);
    } else if (/^\s*(?:`{3,}[^`]*|~~~.*)$/.test(line)) {
      flush(literal);
      literal = false;
      fence = line.trim().match(/^`+|^~+/)[0];
    } else {
      const raw = /\*\.|\||^\s+[-*+]\s/.test(line);
      if (raw !== literal) flush(literal);
      literal = raw;
      lines.push(line);
    }
  }
  flush(!!fence || literal);
  return blocks.join("");
}
function textPreview(path, text, biz = UI.company) {
  const excerpt = text.slice(0, 200000);
  const warning = text.length > excerpt.length ? '<p class="hint">Preview shortened. Download the file for the full text.</p>' : "";
  const source = `<pre>${esc(excerpt)}</pre>`;
  if (!/\.md(?:own|x)?$|\.markdown$/i.test(path)) return warning + source;
  return `${warning}<article class="md docPreview">${fileMarkdown(excerpt, biz)}</article>
    <details class="docSource"><summary>Show original Markdown</summary>${source}</details>`;
}
async function renderFiles() {
  const el = $("#view-files");
  const request = UI.fileRequest = (UI.fileRequest || 0) + 1;
  const company = UI.company;
  const stale = () => company !== UI.company || request !== UI.fileRequest;
  let items = [];
  try { items = await api("GET", "/api/files?path=" + encodeURIComponent(UI.filesPath)); } catch {
    if (stale()) return;
    el.innerHTML = `<div class="empty">Could not load this folder. <button class="btn" data-fx="refresh">Retry</button> <button class="btn" data-dir=".">Open workspace</button></div>`;
    return;
  }
  if (stale()) return;
  const parts = UI.filesPath === "." ? [] : UI.filesPath.split("/");
  const crumb = [`<a data-dir=".">workspace</a>`].concat(parts.map((p, i) => `/ <a data-dir="${esc(parts.slice(0, i + 1).join("/"))}">${esc(p)}</a>`)).join(" ");
  let prev = `<div class="hint">Select a file to preview it. Drop files here to upload them into this folder.</div>`;
  const f = UI.filePreview;
  for (const [key, draft] of fileDrafts) {
    if ((!f || key !== draftKey(f)) && !draft.saving && draft.text === draft.original) fileDrafts.delete(key);
  }
  if (UI.fileMode === "trash") {
    const tr = await api("GET", "/api/files/trash").catch(() => ({ items: [] }));
    prev = `<div class="fhead"><b>Recently deleted</b><span class="hint">kept ${tr.keep_days || 30} days</span>
        <span class="acts"><button class="btn small danger" data-fx="empty">Empty</button><button class="btn small" data-fx="closeprev">Close</button></span></div>
      ${tr.items.length ? tr.items.map((m) => `<div class="titem">${m.dir ? "📁" : "📄"} <span>${esc(m.path)}</span>
        <span class="hint">${new Date(m.deleted * 1000).toLocaleString()}</span><button class="btn small" data-fx="restore" data-id="${esc(m.id)}">Restore</button></div>`).join("")
        : `<div class="hint">Nothing here.</div>`}`;
  } else if (f) {
    const url = co("/api/file?path=" + encodeURIComponent(f));
    const dl = co("/api/file/download?path=" + encodeURIComponent(f));
    const key = draftKey(f);
    const draft = fileDrafts.get(key);
    let txt = draft?.text ?? null;
    if (!draft && isText(f)) {
      try {
        const response = await fetch(url, { headers: coHeaders(), cache: "no-store" });
        if (response.ok) {
          const bytes = await response.arrayBuffer();
          try { txt = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes); }
          catch { txt = false; }
          if (txt && txt.includes("\0")) txt = false;
        }
      } catch { /* Show Retry below. */ }
      if (stale()) return;
    }
    const mtime = fileTime(items, f);
    const editable = typeof txt === "string" && Number.isFinite(mtime);
    const head = `<div class="fhead"><b title="${esc(f)}">${esc(filePath(f).split("/").pop())}</b><span class="acts">
      <a class="btn small" href="${dl}">Download</a>
      ${editable && !draft && UI.fileMode !== "edit" ? `<button class="btn small" data-fx="edit" data-path="${esc(f)}">Edit</button>` : ""}
      ${/(road[ _-]?map|business[ _-]?plan)/i.test(f.split("/").pop()) && editable && !draft && UI.fileMode !== "edit" ? `<button class="btn small" data-fx="approveask" data-path="${esc(f)}" title="Get an approval card for this roadmap. Work already under way carries on; new work from it waits for your Go">Ask me to approve</button>` : ""}
      ${!draft && UI.fileMode !== "edit" ? `<button class="btn small" data-fx="history" data-path="${esc(f)}">Earlier versions</button>` : ""}
      <button class="btn small" data-fx="rename" data-path="${esc(f)}">Rename</button>
      <button class="btn small" data-fx="move" data-path="${esc(f)}">Move</button>
      ${onThisPC() ? `<button class="btn small" data-fx="reveal" data-path="${esc(f)}">Show in folder</button>` : ""}
      <button class="btn small" data-fx="copypath" data-path="${esc(f)}" title="Copy this file's full path on the computer running Workforce">Copy path</button>
      <button class="btn small danger" data-fx="delete" data-path="${esc(f)}">Delete</button></span></div>`;
    if (isImage(f)) prev = head + `<img src="${url}&t=${Date.now()}">`;
    else if (!isText(f) || txt === false) prev = head + `<div class="hint">No preview for this kind of file. Download it to open it.</div>`;
    else if (txt === null) prev = head + `<div class="hint">Could not read this file. <button class="btn" data-fx="refresh">Retry</button></div>`;
    else if (draft || (editable && UI.fileMode === "edit")) {
      if (!draft) fileDrafts.set(key, { original: txt, text: txt, mtime });
      const conflict = draft && draft.mtime !== mtime;
      prev = head + (conflict ? '<p role="alert">The file changed or moved. Copy your edits before discarding this draft to see the latest version.</p>' : "") +
        `<textarea id="fedit" spellcheck="false" aria-label="Edit file"></textarea><div class="row" style="gap:8px;margin-top:8px">
          <button class="btn primary small" data-fx="save" data-path="${esc(f)}" ${conflict || draft?.saving ? "disabled" : ""}>Save</button><button class="btn small" data-fx="canceledit" data-path="${esc(f)}">Discard draft</button></div>`;
    } else prev = head + textPreview(f, txt);
  }
  if (stale()) return;
  const row = (i) => `<div class="fitem" ${i.dir ? `data-dir="${esc(i.path)}"` : `data-file="${esc(i.path)}"`} draggable="true" data-drag="${esc(i.path)}">
      <span class="fname">${i.dir ? "📁" : "📄"} ${esc(i.name)}</span><span class="sz">${!i.dir && i.mtime ? `<time title="${esc(new Date(i.mtime * 1000).toLocaleString())}" class="${now() - i.mtime < 3600 ? "recent" : ""}"><span data-ago="${Number(i.mtime)}">${ago(i.mtime)}</span> ago</time>` : ""}${i.dir ? "" : fmtSize(i.size)}</span>
      <span class="facts">${i.dir ? `<a class="ib" title="Download as zip" href="${co("/api/files/zip?path=" + encodeURIComponent(i.path))}">⬇</a>`
        : `<a class="ib" title="Download" href="${co("/api/file/download?path=" + encodeURIComponent(i.path))}">⬇</a>`}
        <button class="ib" title="Rename" data-fx="rename" data-path="${esc(i.path)}">✎</button>
        <button class="ib" title="Delete" data-fx="delete" data-path="${esc(i.path)}">✕</button></span></div>`;
  el.innerHTML = `<div class="files"><div class="flist" id="fdrop">
    <div class="crumb">${crumb}</div>
    <div class="ftools">
      <button class="btn small primary" data-fx="upload">Upload</button>
      <button class="btn small" data-fx="mkdir">New folder</button>
      <button class="btn small" data-fx="newfile">New file</button>
      <a class="btn small" href="${co("/api/files/zip?path=" + encodeURIComponent(UI.filesPath))}" title="Download this folder as a zip">Zip</a>
      <button class="btn small" data-fx="trash" title="Recently deleted">Deleted</button>
      <button class="btn small" data-fx="copypath" data-path="${esc(UI.filesPath)}" title="Copy this folder's full path on the computer running Workforce">Copy path</button>
      ${onThisPC() ? `<button class="btn small" data-fx="reveal" data-path="${esc(UI.filesPath)}" title="Open this folder in File Explorer">Open folder</button>` : ""}
      <button class="btn small" data-fx="refresh" title="Refresh">↻</button>
      <input type="file" id="fupload" multiple hidden></div>
    <div class="fup" id="fprog"></div>
    ${UI.filesPath !== "." ? `<div class="fitem" data-dir="${esc(parentOf(UI.filesPath))}" data-dropdir="${esc(parentOf(UI.filesPath))}">⬑ ..</div>` : ""}
    ${items.length ? items.map(row).join("") : `<div class="fitem empty">(empty folder)</div>`}
    </div><div class="fprev">${prev}</div></div>`;
  const editor = $("#fedit", el);
  if (editor) {
    const draft = fileDrafts.get(draftKey(f));
    editor.value = draft.text;
    editor.readOnly = !!draft.saving;
    editor.oninput = () => {
      draft.text = editor.value;
      Drafts.put("file|" + draftKey(f), draft.text === draft.original ? "" : JSON.stringify({ text: draft.text, mtime: draft.mtime }));
    };
  }
}
function uploadOne(file, dir, onProgress) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open("POST", co(`/api/files/upload?dir=${encodeURIComponent(dir)}&name=${encodeURIComponent(file.name)}`));
    x.upload.onprogress = (e) => e.lengthComputable && onProgress(e.loaded / e.total);
    x.onload = () => (x.status < 300 ? resolve(JSON.parse(x.responseText)) : reject(new Error((JSON.parse(x.responseText || "{}").detail) || x.statusText)));
    x.onerror = () => reject(new Error("Upload failed"));
    x.send(file);
  });
}
async function uploadFiles(files) {
  if (!files.length) return;
  const dir = UI.filesPath, box = () => $("#fprog");
  let done = 0;
  for (const file of files) {
    try {
      await uploadOne(file, dir, (p) => { const b = box(); if (b) b.innerHTML = `Uploading ${esc(file.name)} (${done + 1} of ${files.length})<div class="bar"><i style="width:${Math.round(p * 100)}%"></i></div>`; });
      done++;
    } catch (e) { toast(`${file.name}: ${e.message}`, "error"); }
  }
  toast(`Uploaded ${done} file${done === 1 ? "" : "s"} to ${dir === "." ? "the workspace" : dir}.`, "report");
  renderFiles();
}
async function earlierVersions(path, company) {
  const dialog = $("#fileHistory"), list = $("#versionList"), preview = $("#versionPreview");
  let url, selected, saving = false;
  const reset = () => {
    if (url) URL.revokeObjectURL(url);
    url = null;
    preview.replaceChildren();
  };
  const current = () => dialog.open && company === UI.company && dialog.onclose === close;
  function close() { reset(); list.replaceChildren(); }
  dialog.onclose = close;
  $("#historyTitle").textContent = "Earlier versions of " + path;
  list.textContent = "Loading…";
  dialog.showModal();
  let data;
  try { data = await api("GET", "/api/history?" + new URLSearchParams({ path, limit: 500 }), undefined, company); }
  catch (err) { if (current()) list.textContent = err.message; return; }
  if (!current()) return;
  if (!data.on || !data.versions.length) {
    list.textContent = data.reason || "No saved versions of this file yet.";
    return;
  }
  const describe = v => [new Date(v.ts * 1000).toLocaleString(), v.by, v.title, v.task_id].filter(Boolean).join(" · ");
  list.replaceChildren(...data.versions.map(v => {
    const button = document.createElement("button");
    button.className = "btn";
    button.textContent = describe(v);
    button.onclick = async () => {
      if (saving) return;
      selected?.removeAttribute("aria-pressed");
      selected = button;
      button.setAttribute("aria-pressed", "true");
      reset();
      preview.textContent = "Loading this version…";
      const params = new URLSearchParams({ path, id: v.id });
      try {
        const response = await fetch("/api/history/file?" + params, { headers: coHeaders(company) });
        if (!response.ok) throw new Error((await response.json()).detail || "Cannot load this version.");
        const blob = await response.blob();
        const text = isText(path) ? await blob.slice(0, 200000).text() : null;
        if (!current() || selected !== button) return;
        reset();
        url = URL.createObjectURL(blob);
        preview.innerHTML = `<p>${esc(describe(v))}</p>
          <a class="btn small" download="${esc(baseName(path))}" href="${url}">Download version</a>
          <button class="btn small primary">Put back</button><p role="status"></p>`;
        if (isImage(path)) {
          const img = new Image();
          img.alt = path;
          img.src = url;
          preview.append(img);
        } else if (text !== null && !text.includes("\0")) {
          const pre = document.createElement("pre");
          pre.textContent = text + (blob.size > 200000 ? "\n… Preview shortened. Download for the full file." : "");
          preview.append(pre);
        } else $("p[role]", preview).textContent = "Download this version to inspect it.";
        const put = $("button", preview);
        put.disabled = typeof data.now !== "string";
        put.onclick = async () => {
          if (saving || !current() || !confirm(`Put back ${path} from ${describe(v)}? Workforce saves the current file first.`)) return;
          saving = put.disabled = true;
          try {
            await post("/api/history/restore", { path, id: v.id, now: data.now }, company);
            if (current()) dialog.close();
            if (company === UI.company) {
              toast("Put back " + path + ".", "report");
              if (UI.filePreview === path && UI.fileMode !== "edit") renderFiles();
            }
          } catch (err) {
            if (current()) $("p[role]", preview).textContent = err.message;
          } finally { saving = false; }
        };
      } catch (err) {
        if (current() && selected === button) preview.textContent = err.message;
      }
    };
    return button;
  }));
}

async function fileAction(t) {
  const fx = t.dataset.fx, path = t.dataset.path;
  const company = UI.company, key = path && draftKey(path), draft = fileDrafts.get(key);
  const affected = [];
  const discardDrafts = () => {
    for (const [id, entry, text] of affected) {
      if (fileDrafts.get(id) === entry && entry.text === text && !entry.saving) fileDrafts.delete(id);
    }
  };
  if (["delete", "move", "rename", "canceledit"].includes(fx)) {
    const prefix = filePath(path).replace(/\/$/, "") + "/";
    for (const [id, entry] of fileDrafts) {
      const [biz, file] = JSON.parse(id);
      if (id !== key && (fx === "canceledit" || biz !== company || !file.startsWith(prefix))) continue;
      if (entry.saving) return toast("Wait for the save to finish.", "report");
      affected.push([id, entry, entry.text]);
    }
    if (affected.some(([, entry]) => entry.text !== entry.original) && !confirm("Discard your unsaved changes?")) return;
    if (fx === "canceledit") fileDrafts.delete(key);
  }
  if (fx === "history") return earlierVersions(path, company);
  if (fx === "upload") return $("#fupload").click();
  if (fx === "refresh") return renderFiles();
  if (fx === "trash") { UI.fileMode = "trash"; UI.filePreview = null; return renderFiles(); }
  if (fx === "closeprev" || fx === "canceledit") { UI.fileMode = null; return renderFiles(); }
  if (fx === "edit") { UI.fileMode = "edit"; return renderFiles(); }
  if (fx === "mkdir") { const name = prompt("New folder name:"); if (name) { await post("/api/files/mkdir", { dir: UI.filesPath, name }); renderFiles(); } return; }
  if (fx === "newfile") {
    const name = prompt("New file name (e.g. notes.md):"); if (!name) return;
    const p = (UI.filesPath === "." ? "" : UI.filesPath + "/") + name;
    await post("/api/files/write", { path: p, text: "", create: true }); UI.filePreview = p; UI.fileMode = "edit"; return renderFiles();
  }
  if (fx === "save") {
    if (!draft || draft.saving) return;
    draft.saving = t.disabled = $("#fedit").readOnly = true;
    try {
      if (draft.text !== draft.original) {
        const rows = await api("GET", "/api/files?path=" + encodeURIComponent(parentOf(path)), undefined, company);
        if (fileTime(rows, path) !== draft.mtime) {
          toast("File changed or moved. Your edits are still in the draft.", "error");
          return;
        }
        await post("/api/files/write", { path, text: draft.text, expected_mtime: draft.mtime }, company);
        toast("Saved.", "report");
      }
      fileDrafts.delete(key);
      if (company === UI.company && UI.filePreview === path) UI.fileMode = null;
    } finally {
      draft.saving = false;
      if (company === UI.company && UI.filePreview === path) renderFiles();
    }
    return;
  }
  if (fx === "rename") {
    const name = prompt("New name:", path.split("/").pop()); if (!name || name === path.split("/").pop()) return;
    const r = await post("/api/files/rename", { path, new_name: name }); discardDrafts(); if (UI.filePreview === path) UI.filePreview = r.path; return renderFiles();
  }
  if (fx === "move") {
    const dest = prompt("Move to which folder? (a path inside the workspace; . is the top)", parentOf(path)); if (dest == null) return;
    const r = await post("/api/files/move", { path, dest_dir: dest.trim() || "." }); discardDrafts(); if (UI.filePreview === path) UI.filePreview = r.path; return renderFiles();
  }
  if (fx === "delete") {
    if (!confirm(`Delete ${path}? You can restore it from Deleted for 30 days.`)) return;
    await post("/api/files/delete", { path }); discardDrafts(); if (UI.filePreview === path) { UI.filePreview = null; UI.fileMode = null; } return renderFiles();
  }
  if (fx === "restore") { const r = await post("/api/files/restore", { id: t.dataset.id }); toast(`Restored ${r.path}.`, "report"); return renderFiles(); }
  if (fx === "empty") { if (confirm("Permanently delete everything in Deleted?")) { await post("/api/files/empty_trash"); renderFiles(); } return; }
  if (fx === "approveask") { await post("/api/files/ask_approval", { path }); return toast("It's under \"Questions for you\" now. New work from it waits for your Go.", "report"); }
  if (fx === "reveal") { await post("/api/files/reveal", { path }); return toast("Opened in File Explorer on this PC.", "report"); }
  if (fx === "copypath") {
    const r = await fetch(co("/api/files/abspath?path=" + encodeURIComponent(path)), { headers: coHeaders() }).then((x) => x.json());
    return toast(await copyText(r.path) ? `Copied: ${r.path}` : `Couldn't copy; the path is ${r.path}`, "report");
  }
}
$("#view-files").addEventListener("click", (e) => {
  const t = e.target.closest("[data-fx]");
  if (t) { e.stopPropagation(); e.preventDefault(); fileAction(t).catch(() => {}); return; }
  if (e.target.closest(".facts a")) e.stopPropagation();   // download links shouldn't also select the row
  const f = e.target.closest("[data-file]");
  if (f && f.dataset.file !== UI.filePreview) UI.fileMode = null;
});
$("#view-files").addEventListener("change", (e) => { if (e.target.id === "fupload") uploadFiles([...e.target.files]); });
$("#view-files").addEventListener("dragover", (e) => { if (e.dataTransfer.types.includes("Files") || UI.dragging) { e.preventDefault(); const d = e.target.closest("[data-dir]"); document.querySelectorAll(".fitem.drop").forEach((x) => x !== d && x.classList.remove("drop")); if (UI.dragging && d) d.classList.add("drop"); else if (!UI.dragging) $("#fdrop")?.classList.add("dropping"); } });
$("#view-files").addEventListener("dragleave", (e) => { if (!e.currentTarget.contains(e.relatedTarget)) { $("#fdrop")?.classList.remove("dropping"); document.querySelectorAll(".fitem.drop").forEach((x) => x.classList.remove("drop")); } });
$("#view-files").addEventListener("dragstart", (e) => { const r = e.target.closest("[data-drag]"); if (r) { UI.dragging = r.dataset.drag; e.dataTransfer.setData("text/plain", r.dataset.drag); } });
$("#view-files").addEventListener("dragend", () => { UI.dragging = null; });
$("#view-files").addEventListener("drop", async (e) => {
  e.preventDefault(); $("#fdrop")?.classList.remove("dropping");
  const d = e.target.closest("[data-dir]");
  if (UI.dragging) {
    const src = UI.dragging; UI.dragging = null;
    if (d && d.dataset.dir !== src && d.dataset.dir !== parentOf(src)) { await post("/api/files/move", { path: src, dest_dir: d.dataset.dir }).catch(() => {}); renderFiles(); }
    return;
  }
  uploadFiles([...e.dataTransfer.files]);
});

// ---------------------------------------------------------------- drawer
function staffStatus(a) {
  return ({acting:"Working", thinking:"Planning", waiting:"Waiting for the team", blocked:"Waiting for an answer", idle:"Idle", paused:"Paused", error:"Needs attention"})[a.status] || a.status;
}

function staffOverview(a, assigned, delegated) {
  const current = assigned.find(t => t.id === a.current_task_id) || assigned.find(t => t.status === "in_progress");
  const heading = text => '<div class="section-h">' + esc(plainText(text)) + '</div>';
  const row = (text, ts) => '<div class="staffRow">' + (ts ? '<time>' + clock(ts) + '</time>' : '') +
    '<span>' + esc(plainText(text)) + '</span></div>';
  const active = current ? '<strong>' + esc(plainText(current.title)) + '</strong>' + taskChain(current) : "";
  const state = a.status === "paused" ? "Paused" : a.status === "idle" && !current ? "No current assignment" :
    a.activity ? plainText(a.activity) : staffStatus(a);
  let html = '<section class="staffNow">' + heading("Right now") + active + '<p>' + esc(state) + '</p>' +
    (current && a.progress != null ? '<progress max="100" value="' + esc(a.progress) + '"></progress> ' + esc(a.progress) + '%' : "") +
    '<small>Updated ' + ago(a.last_activity_ts) + ' ago</small></section>';
  const steps = [];
  for (const entry of (S.logs[a.id] || []).slice(-100).reverse()) {
    if (entry.kind !== "tool") continue;
    const text = PlainWords.staffStep(entry.text);
    if (steps.at(-1)?.text !== text) steps.push({text, ts:entry.ts});
    if (steps.length === 6) break;
  }
  if (steps.length) html += '<section>' + heading("Recent steps") + steps.map(e => row(e.text, e.ts)).join("") + '</section>';
  const queue = (a.queue || []).map(id => S.tasks[id]).filter(t => t && assigned.includes(t) && t !== current);
  const next = [...queue, ...assigned.filter(t => t !== current && !queue.includes(t))];
  if (next.length) html += '<section>' + heading("Up next") + next.map(t => row(t.status === "blocked" ?
    "Waiting · " + t.title + (t.waiting_for || t.infra ? " — " + (t.waiting_for || t.infra) : "") : t.title)).join("") + '</section>';
  if (delegated.length) html += '<section>' + heading("With the team") +
    delegated.slice(0,6).map(t => row(t.title + " · " + (t.assignee_id ? nameOf(t.assignee_id) : "Unassigned"))).join("") + '</section>';
  const midnight = new Date().setHours(0,0,0,0) / 1000;
  const done = Object.values(S.tasks).filter(t => t.assignee_id === a.id && t.status === "done" && t.updated_ts >= midnight)
    .sort((a,b) => b.updated_ts - a.updated_ts);
  if (done.length) html += '<section>' + heading("Finished today · " + done.length) + done.map((t, index) => {
    const paths = new Set();
    findPaths(String(t.result || "").slice(0, 12000), (shown, path) => { paths.add(path); return shown; });
    const files = [...paths].map(path => '<a class="fp staffFile" href="#" data-fp="' +
      esc(path) + '" data-fpco="' + esc(UI.company) + '" title="' + esc(path) + '">' +
      esc(path.split(/[\\/]/).pop()) + '</a>').join("");
    return (index === 4 ? '<details><summary>Show ' + (done.length - 4) + ' earlier tasks</summary>' : '') +
      row(t.title, t.updated_ts) + (paths.size ? '<details><summary>' + paths.size +
      (paths.size === 1 ? ' file' : ' files') + ' mentioned in the report</summary>' + files + '</details>' : '');
  }).join("") + (done.length > 4 ? '</details>' : '') + '</section>';
  return '<div class="staffOverview">' + html + '</div>';
}

function renderDrawer() {
  const dr = $("#drawer");
  const a = S.agents[UI.sel];
  if (!a) { dr.classList.remove("open"); dr.dataset.who = ""; return; }
  dr.classList.add("open");
  const tier = S.config.tiers[a.tier] || {};
  const boss = a.parent_id ? S.agents[a.parent_id] : null;
  const isAlive = alive(a);
  const myTasks = Object.values(S.tasks).filter((t) => t.assignee_id === a.id && ["pending", "queued", "in_progress", "blocked"].includes(t.status));
  const delegated = Object.values(S.tasks).filter((t) => t.assigned_by === a.id && ["pending", "queued", "in_progress", "blocked"].includes(t.status));
  const history = (a.task_history || []).slice(-10).reverse().map((id) => S.tasks[id]).filter(Boolean);
  const actions = !isAlive ? "" : `<div class="actions">
      ${a.status === "paused" ? `<button class="btn small" data-act="resume">▶ Resume</button>` : `<button class="btn small" data-act="pause">⏸ Pause</button>`}
      <button class="btn small" data-act="message">✉ Message</button></div>`;
  const manage = !isAlive ? "" : `<div class="actions">
      ${a.status === "error" ? `<button class="btn small" data-act="resume">↻ Retry</button>` : ""}
      ${a.kind === "worker" ? `<button class="btn small" data-act="assign">＋ Assign task</button>` : ""}
      ${a.kind === "leader" ? `<button class="btn small" data-act="directive">➜ Give directive</button><button class="btn small" data-act="hire">+ Hire report</button>
        <button class="btn small" data-act="layer">⧉ Insert layer above team</button>` : ""}
      <button class="btn small" data-act="budget">Budget</button>
      ${a.kind === "worker" && !myTasks.length ? `<button class="btn small" data-act="promote">⇧ Promote</button>` : ""}
      <button class="btn small" data-act="coach">🎯 Coach</button>
      <button class="btn small" data-act="model">Change model</button>
      ${a.kind === "worker" ? `<button class="btn small" data-act="restart">⟳ Fresh context</button>` : ""}
      <button class="btn small" data-act="move">⇄ Move</button>
      <button class="btn small danger" data-act="replace">♻ Fire &amp; replace</button>
      <button class="btn small danger" data-act="fire">✕ Fire</button></div>`;
  const head = `<div class="dh"><div class="r"><span class="dot s-${a.status}"></span><h2>${esc(a.name)}</h2><span class="pill">${esc(staffStatus(a))}</span>
      ${pipBadge(a)}<button class="x" data-act="close">×</button></div>
      <div style="color:var(--muted)">${esc(titled(a) ? a.kind : a.title + " · " + a.kind)}${boss ? " · reports to " + esc(boss.name) : " · reports to you"}${mateOf(a) ? " · assists " + esc(mateOf(a).name) : ""}</div>
      ${a.stuck ? `<div class="stuckmsg card" style="width:auto;cursor:default;padding:6px 9px;border-color:var(--red)">⚠ ${esc(a.stuck_plain || "Stuck: " + a.stuck_reason)}</div>` : ""}
      ${!isAlive ? `<div class="banner" style="margin:0">Fired by ${esc(nameOf(a.fired_by))}: ${esc(a.fire_reason)}${a.replaced_by ? " · replaced by " + esc(nameOf(a.replaced_by)) : ""}</div>` : ""}
      ${actions}</div>`;
  const body = `<div class="kv">
      <span class="k">Model</span><div>${esc(modelName(a))}<details><summary>Details</summary>${brainLine(a, tier)}
        ${isAlive ? '<button class="btn small" data-act="retier">Change default tier</button>' : ""}</details></div>
      <span class="k">${a.kind === "leader" ? "Charter" : "Specialty"}</span><span>${esc(a.specialty || "—")}</span>
      <span class="k">Activity</span><span>${readable(a.activity)} <span style="color:var(--dim)">(${ago(a.last_activity_ts)} ago)</span></span>
      <span class="k">Record</span><span>${a.tasks_done} done · ${a.tasks_failed} failed · stuck ${a.times_stuck}× · ${a.kind === "leader" ? a.turns + " turns" : a.steps + " steps"}</span>
      ${a.ctx_window ? `<span class="k">Context</span><span>${ctxBar(a, true)}${fmtTok(a.ctx_tokens)} of ${fmtTok(a.ctx_window)} (${Math.round(a.ctx_pct)}%)${a.restarts ? ` · compacted or restarted ${a.restarts}×` : ""}${a.runaway ? ` · <b style="color:var(--amber)">runaway: ${esc(a.runaway)}</b>` : ""}</span>` : ""}
      <span class="k" title="Total tokens used since hired, not context. Never a reason to restart or fire.">Tokens used</span><span title="Total tokens used since hired, not context. Never a reason to restart or fire.">${fmtTok(a.tokens_in)} in · ${fmtTok(a.tokens_out)} out since hired${a.cost_usd ? " · $" + a.cost_usd.toFixed(3) : ""}</span>
      ${budgetOf(a) ? `<span class="k" title="Covers them and everyone below them. Only Claude counts unless budget_counts_local is on.">Budget</span><span>${budgetBar(a, true)}${esc(budgetOf(a).text)} (${Math.round(budgetOf(a).pct)}%)${budgetOf(a).tripped ? ` · <b style="color:var(--red)">reached: team paused</b>` : ""} <button class="linkbtn" data-act="budget">Edit</button></span>` : ""}
      <span class="k">Hired</span><span>${clock(a.hired_ts)} by ${esc(nameOf(a.hired_by))}${a.replaces ? " · replaced " + esc(nameOf(a.replaces)) : ""}</span>
    </div>
    ${perfBlock(a)}
    ${pipBlock(a)}
    ${a.role_tag ? `<div><div class="section-h">Role</div><div class="box" style="margin-top:6px">${esc(a.role_tag)}</div></div>` : ""}
    ${a.guidance ? `<div><div class="section-h">Coaching notes from management</div><div class="box guidance" style="margin-top:6px">${readable(a.guidance)}</div></div>` : ""}
    ${myTasks.length ? `<div><div class="section-h">${a.kind === "leader" ? "Assignments" : "Current & queued"}</div>${myTasks.map((t) => `<div class="box" style="margin-top:6px"><b>${esc(t.title)}</b> <span class="badge">${t.status}</span>\n${readable(t.instructions)}</div>`).join("")}</div>` : ""}
    ${a.kind === "leader" && delegated.length ? `<div><div class="section-h">Delegated, still open</div><div class="box" style="margin-top:6px">${delegated.map((t) => `• ${esc(t.title)} → ${esc(t.assignee_id ? nameOf(t.assignee_id) : "UNASSIGNED")} [${t.status}]`).join("\n")}</div></div>` : ""}
    ${a.kind === "leader" ? `<div><div class="section-h">Notebook</div><div class="box" style="margin-top:6px">${readable(a.notebook || "(empty)")}</div></div>` : ""}
    ${a.kind === "leader" && a.last_turn_summary ? `<div><div class="section-h">Last turn</div><div class="box" style="margin-top:6px">${readable(a.last_turn_summary)}</div></div>` : ""}
    <div><div class="section-h">Activity log</div><div class="log" id="dlog" style="margin-top:6px"></div></div>
    ${history.length ? `<div><div class="section-h">Task history</div>${history.map((t) => `<div class="box" style="margin-top:6px"><b>${esc(t.title)}</b> <span class="badge">${t.status}</span>\n${esc(t.result)}</div>`).join("")}</div>` : ""}`;
  const key = JSON.stringify([UI.company, S.logs[a.id]?.at(-1)?.ts, a, S.metrics.agents[a.id], myTasks.map((t) => t.status), delegated.map((t) => t.status + t.assignee_id), history.length, Math.floor(now() / 5)]);
  if (dr.dataset.k !== key) {
    const logEl = $("#dlog");
    const keepScroll = logEl && UI.logRendered.id === a.id ? logEl.scrollTop : null;
    const stick = logEl ? logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 30 : true;
    // The same person's window redraws every few seconds: keep your place in it, and in the boxes inside it.
    const same = dr.dataset.who === a.id && dr.dataset.company === UI.company, inner = () => dr.querySelectorAll(".dbody .box, .dbody .le .tx");
    const top = same && $(".dbody", dr) ? $(".dbody", dr).scrollTop : 0;
    const boxes = new Map(same ? [...inner()].filter((x) => x.scrollTop > 0).map((x) => [x.textContent, x.scrollTop]) : []);
    const expanded = new Set(same ? [...dr.querySelectorAll("details[open]")].map((x) => x.textContent) : []);
    const overview = isAlive ? staffOverview(a, myTasks, delegated) : "";
    const wasOpen = same && dr.querySelector(".staffMore")?.open;
    dr.dataset.company = UI.company;
    dr.innerHTML = head + `<div class="dbody">${overview}<details class="staffMore" ${wasOpen || !isAlive ? "open" : ""}>
      <summary>Manage staff, model and history</summary><div>${manage}${body}</div></details></div>`;
    dr.dataset.k = key;
    dr.dataset.who = a.id;
    UI.logRendered = { id: null, n: 0 };
    renderLog(a.id, keepScroll, stick);
    if (expanded.size) dr.querySelectorAll("details").forEach((x) => { if (expanded.has(x.textContent)) x.open = true; });
    if (boxes.size) inner().forEach((x) => { if (boxes.has(x.textContent)) x.scrollTop = boxes.get(x.textContent); });
    $(".dbody", dr).scrollTop = top;
  } else renderLog(a.id);
}
function plainText(text, kind) { return PlainWords.describe(text, S, kind); }
function exactDetails(text) {
  return `<details class="exactDetails"><summary>Details</summary><pre>${esc(text)}</pre></details>`;
}
function readable(text, kind = "", format = esc) {
  const summary = plainText(text, kind);
  return summary === text ? format(text) : format(summary) + exactDetails(text);
}
function displayModel(key) {
  const tier = S.config.tiers[key];
  return tier?.model || tier?.label || String(key || "Default model").replaceAll("_", " ");
}
function logLine(e) {
  return `<div class="le ${e.kind}"><span class="ts">${clock(e.ts)}</span><span class="kd">${esc(({tool:"Action",thought:"Update",result:"Result",system:"Team"})[e.kind] || e.kind)}</span><div class="tx">${readable(e.text, e.kind)}</div></div>`;
}
function renderLog(id, keepScroll = null, stick = true) {
  const el = $("#dlog"); if (!el) return;
  const logs = S.logs[id] || [];
  if (UI.logRendered.id !== id) { el.innerHTML = logs.map(logLine).join(""); UI.logRendered = { id, n: logs.length, last: logs[logs.length - 1] };
    el.scrollTop = keepScroll != null && !stick ? keepScroll : el.scrollHeight; return; }
  const idx = logs.indexOf(UI.logRendered.last);
  const fresh = idx >= 0 ? logs.slice(idx + 1) : logs.slice(-5);
  if (!fresh.length) return;
  const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 30;
  el.insertAdjacentHTML("beforeend", fresh.map(logLine).join(""));
  UI.logRendered.last = logs[logs.length - 1];
  if (nearBottom) el.scrollTop = el.scrollHeight;
}
async function selectAgent(id) {
  UI.sel = id; $("#drawer").dataset.k = "";
  render();
  try { const full = await api("GET", `/api/agents/${id}/log`); S.logs[id] = full.map((e) => ({ ...e, agent_id: id })); UI.logRendered = { id: null }; $("#drawer").dataset.k = ""; render(); } catch {}
}

// ---------------------------------------------------------------- modal forms
function tierOptions(kind, includeTop) {
  const h = S.config.hiring;
  let names = kind === "leader" ? [...(includeTop ? [h.top_tier] : []), ...h.leader_tiers] : h.worker_tiers;
  return [...new Set(names)].map((n) => {
    const t = S.config.tiers[n] || {};
    const na = t.available === false;
    return { value: n, disabled: na, label: `${n}: ${t.label || ""}${n === "gpt_coder" ? " · Code, ComfyUI, local models and web pages" : ""}${isFree(n) ? " · free" : ""}${na ? " (not installed)" : ""}` };
  });
}
function form({ title, fields, submit = "Save", danger = false, onSubmit }) {
  const m = $("#modal"), key = (f) => `form|${UI.company}|${title}|${f.name}`;
  const draft = (f) => f.value ? "" : `data-draft="${esc(key(f))}"`;       // only boxes that open empty
  const keys = fields.filter((f) => f.name && !f.value).map(key);
  m.innerHTML = `<form class="mbox"><h3>${esc(title)}</h3>${fields.map((f) => {
    if (f.type === "info") return `<div class="hint">${esc(f.text)}</div>`;
    if (f.type === "checkbox") return `<label class="cb"><input type="checkbox" name="${esc(f.name)}" ${f.value ? "checked" : ""}> ${esc(f.label)}</label>`;
    if (f.type === "checks") return `<label>${esc(f.label)}<div class="checks">${f.options.map((o) => `<label class="cb"><input type="checkbox" name="${esc(f.name)}" value="${esc(o.value)}"> ${esc(o.label)}</label>`).join("")}</div></label>`;
    if (f.type === "select") return `<label>${esc(f.label)}<select name="${esc(f.name)}">${f.options.map((o) => `<option value="${esc(o.value)}" ${o.value === f.value ? "selected" : ""} ${o.disabled ? "disabled" : ""}>${esc(o.label)}</option>`).join("")}</select></label>`;
    if (f.type === "textarea") return `<label>${esc(f.label)}<textarea name="${esc(f.name)}" ${draft(f)} placeholder="${esc(f.placeholder || "")}">${esc(f.value || "")}</textarea></label>`;
    return `<label>${esc(f.label)}<input name="${esc(f.name)}" ${f.type ? "" : draft(f)} type="${esc(f.type || "text")}" value="${esc(f.value ?? "")}" placeholder="${esc(f.placeholder || "")}"></label>`;
  }).join("")}<div class="foot"><button type="button" class="btn" data-close>Cancel</button><button class="btn ${danger ? "danger" : "primary"}">${esc(submit)}</button></div></form>`;
  m.classList.add("open");
  const fm = $("form", m);
  const first = fm.querySelector("input:not([type=checkbox]),textarea"); if (first) first.focus();
  fm.onsubmit = async (e) => {
    e.preventDefault();
    const v = {};
    // Look fields up by their name attribute, not fm.elements[name]: a field called "length", "item" or "0" (a
    // table's column) would hit the form's own properties instead.
    const named = (n) => `[name="${CSS.escape(n)}"]`;
    fields.forEach((f) => {
      if (f.type === "checkbox") v[f.name] = fm.querySelector(named(f.name)).checked;
      else if (f.type === "checks") v[f.name] = [...fm.querySelectorAll(`input${named(f.name)}:checked`)].map((i) => i.value);
      else if (f.name) v[f.name] = fm.querySelector(named(f.name)).value.trim();
    });
    try { await onSubmit(v); keys.forEach(Drafts.clear); closeModal(); } catch {}
  };
}
function closeModal(answerChosen = false) {
  if (!answerChosen && $("#modal .askdlg")) toast("Nothing sent. The question is still open.", "report");
  $("#modal").classList.remove("open"); $("#modal").innerHTML = "";
}

function act(kind) {
  const a = S.agents[UI.sel]; if (!a) return;
  const id = a.id;
  const allLeaders = leaders().filter((l) => l.id !== id);
  // Workers someone can be put under, as their assistant: not temporary staff, and not an assistant themselves.
  const asMate = (list) => list.filter((w) => alive(w) && w.id !== id && w.kind === "worker" && w.role_tag !== "temp" && !mateOf(w))
    .map((w) => ({ value: w.id, label: `${who(w)} (as their assistant)` }));
  const canAssist = a.kind === "worker" && a.role_tag !== "temp" && !Object.values(S.agents).some((x) => alive(x) && x.helps === id);
  const A = {
    close: () => { UI.sel = null; render(); },
    pause: () => post(`/api/agents/${id}/pause`),
    resume: () => post(`/api/agents/${id}/resume`),
    assign: () => form({ title: `Assign a task to ${a.name}`, submit: "Assign", fields: [
      { name: "title", label: "Title", placeholder: "e.g. Paint batch 3 covers" },
      { name: "instructions", type: "textarea", label: "Brief" },
      { type: "info", text: "Definition of done (optional), one check per line. When they report success these are checked; a failed check sends the task back to them (twice at most)." },
      { name: "done_checks", type: "textarea", label: "Done checks", placeholder: "exists site/index.html\nglob art/batch3/*.png 18\nimage_min art/batch3/*.png 2400x3000\npdf_pages_min book/book.pdf 30\ntext_contains README.md ## Install" }],
      onSubmit: (v) => post(`/api/agents/${id}/task`, { title: v.title, instructions: v.instructions, done_checks: v.done_checks || null }) }),
    message: () => window.wfChat.open(id),
    directive: () => form({ title: `Directive to ${who(a)}`, submit: "Send", fields: [
      { type: "info", text: a.parent_id ? "A direct order skips the chain of command. Their top executive is told for awareness." : "" },
      { name: "text", type: "textarea", label: "What should they make happen?" },
      { name: "plan", type: "checkbox", label: "Plan first: they send you a short plan, and no work goes out until you say Go" }],
      onSubmit: (v) => post("/api/directives", { text: v.text, to_id: id, plan: v.plan }) }),
    hire: () => form({ title: `Hire under ${a.name}`, submit: "Hire", fields: [
      { name: "kind", type: "select", label: "Kind", value: "worker", options: [{ value: "worker", label: "Worker (hands-on)" }, { value: "leader", label: "Leader (builds their own team)" }] },
      { name: "title", label: "Title", placeholder: "e.g. Illustrator, Head of QA" },
      ...(asMate(kids(id)).length ? [{ name: "under", type: "select", label: "Works under", value: id,
        options: [{ value: id, label: who(a) }, ...asMate(kids(id))] }] : []),
      { name: "tier", type: "select", label: "Tier", options: [...tierOptions("worker"), ...tierOptions("leader")] },
      { name: "specialty", type: "textarea", label: "Specialty / charter" },
      { name: "first_task", type: "textarea", label: "First task (optional)", placeholder: "Leave blank and their boss assigns work." }],
      onSubmit: ({ under, ...v }) => post("/api/hire", { ...v, parent_id: under || id }) }),
    layer: () => form({ title: `Insert a new leader under ${a.name}, over some of their team`, submit: "Create layer", fields: [
      { name: "over", type: "checks", label: "Move these direct reports under the new leader", options: kids(id).map((k) => ({ value: k.id, label: who(k) })) },
      { name: "title", label: "New leader's title", placeholder: "e.g. VP Product" },
      { name: "tier", type: "select", label: "Tier", options: tierOptions("leader", true) },
      { name: "specialty", type: "textarea", label: "Charter" }],
      onSubmit: (v) => post("/api/insert_layer", v) }),
    move: () => form({ title: `Move ${a.name} (and their team)`, submit: "Move", fields: [
      { name: "new_parent_id", type: "select", label: "New boss", options: [{ value: "", label: "(top level: report to you)" }, ...allLeaders.map((l) => ({ value: l.id, label: who(l) })), ...(canAssist ? asMate(Object.values(S.agents)) : [])] }],
      onSubmit: (v) => post(`/api/agents/${id}/move`, v) }),
    promote: () => form({ title: `Promote ${a.name} to leader`, submit: "Promote", fields: [
      { name: "title", label: "New title", value: "Lead " + a.title }, { name: "tier", type: "select", label: "Leader tier", options: tierOptions("leader") }],
      onSubmit: (v) => post(`/api/agents/${id}/promote`, v) }),
    budget: () => form({ title: `Budget for ${a.name}'s team`, submit: "Set", fields: budgetFields(a.token_budget, a.budget_period, a.budget_cost_usd),
      onSubmit: (v) => post(`/api/agents/${id}/budget`, budgetBody(v)) }),
    coach: () => form({ title: `Coach ${a.name}`, submit: "Save coaching notes", fields: [
      { type: "info", text: "Standing instructions they'll see in every task (replaces their current notes). Replacements inherit them." },
      { name: "text", type: "textarea", label: "Coaching notes", value: a.guidance || "", placeholder: "- Re-read the brief before starting\n- Name output files explicitly" }],
      onSubmit: (v) => post(`/api/agents/${id}/guidance`, { text: v.text }) }),
    model: () => pickModel(a),
    retier: () => form({ title: `Change ${a.name}'s tier`, submit: "Change tier", fields: [
      { type: "info", text: "Same person, notes and work; a different brain from their next turn or task. Free tiers save Claude tokens." },
      { name: "tier", type: "select", label: "New tier", value: a.tier, options: tierOptions(a.kind, a.kind === "leader") },
      { name: "reason", label: "Reason", placeholder: "e.g. reliable enough for a free tier" }],
      onSubmit: (v) => post(`/api/agents/${id}/tier`, { tier: v.tier, reason: v.reason || "Set by the boss" }) }),
    restart: () => form({ title: `Restart ${a.name} with a fresh context`, submit: "Restart", fields: [
      { type: "info", text: "Stops their current run and gives them the same task again, with handoff notes instead of the long conversation. Not a firing." },
      { name: "reason", label: "Reason", placeholder: "e.g. context nearly full" }],
      onSubmit: (v) => post(`/api/agents/${id}/restart`, { reason: v.reason || "Restarted by the boss with a fresh context" }) }),
    replace: () => form({ title: `Fire & replace ${a.name}`, submit: "Fire and replace", danger: true, fields: [
      { type: "info", text: "The replacement inherits their open work, notes" + (a.kind === "leader" ? ", notebook and team." : ".") },
      { name: "reason", label: "Reason (shown to the replacement)", value: a.stuck ? a.stuck_reason : "" },
      { name: "tier", type: "select", label: "Replacement tier", value: a.tier, options: tierOptions(a.kind, a.kind === "leader" && !a.parent_id) }],
      onSubmit: (v) => post(`/api/agents/${id}/fire`, { reason: v.reason || "Replaced by the boss", replace: true, tier: v.tier }) }),
    fire: () => form({ title: `Fire ${a.name}`, submit: "Fire", danger: true, fields: [
      { type: "info", text: a.kind === "leader" ? "Their team moves up to their boss; their open work becomes unassigned." : "Their open tasks become unassigned for their manager to reassign." },
      { name: "reason", label: "Reason" }],
      onSubmit: (v) => post(`/api/agents/${id}/fire`, { reason: v.reason || "Fired by the boss", replace: false }) }),
  };
  A[kind] && A[kind]();
}

// ---------------------------------------------------------------- toasts
// Copy to the clipboard. navigator.clipboard needs https or this PC; over plain http (a phone on Wi-Fi) fall back to the
// older select-and-copy way.
async function copyText(text) {
  try { if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); return true; } } catch {}
  const ta = document.createElement("textarea");
  ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0";
  document.body.appendChild(ta); ta.select();
  let ok = false; try { ok = document.execCommand("copy"); } catch {}
  ta.remove(); return ok;
}
function toast(text, kind = "", recorded = false) {
  if (!recorded) window.savePopup?.(text);
  const t = document.createElement("div");
  t.className = "toast " + kind; t.textContent = text;
  const close = document.createElement("button");
  close.type = "button";
  close.setAttribute("aria-label", "Dismiss notification");
  close.textContent = "\u00d7";
  close.onclick = () => t.remove();
  t.appendChild(close);
  const box = $("#allPanel")?.open ? $("#allNotices") : $("#toasts");
  box.appendChild(t);
  while (box.children.length > 2) box.firstChild.remove();
  // Long enough to read (longer for longer text and for errors), and never gone while the mouse is on it.
  const ms = kind === "error" ? 15000 : 5000;
  let timer = setTimeout(() => t.remove(), ms);
  t.onmouseenter = () => clearTimeout(timer);
  t.onmouseleave = () => { clearTimeout(timer); timer = setTimeout(() => t.remove(), 5000); };
}

// ---------------------------------------------------------------- events
document.addEventListener("click", (e) => {
  const dt = e.target.closest("[data-dtree]");
  if (dt) { e.preventDefault(); e.stopPropagation(); openDirectiveTree(dt.dataset.dtree); return; }
  const pc = e.target.closest("[data-planchange]");
  if (pc) { const inp = pc.closest(".q").querySelector("[data-qin]"); if (!/^B\)/.test(inp.value)) inp.value = "B) Change it: " + inp.value; inp.focus(); inp.setSelectionRange(inp.value.length, inp.value.length); return; }
  const skip = e.target.closest("[data-qskip]");
  if (skip) {
    const q = S.questions[skip.dataset.qskip];
    if (q) skipQuestion(UI.company, UI.companyMeta?.name || UI.company, nameOf(q.from_id), q, q.text);
    return;
  }
  const qr = e.target.closest("[data-qreply]");
  if (qr) {
    const id = qr.dataset.qreply;
    const note = qr.closest(".q")?.querySelector("[data-qin]")?.value.trim() || "";
    answerQuestion(id, qr.dataset.send, note);
    return;
  }
  const qa = e.target.closest("[data-qask],[data-qexplain]");
  if (qa) {
    if (qa.dataset.qexplain) { askCard(qa.dataset.qexplain, ""); return; }
    const inp = qa.closest(".q").querySelector("[data-qin]"), v = inp.value.trim();
    if ((S.questions[qa.dataset.qask]?.plan_for || S.questions[qa.dataset.qask]?.roadmap_for) && emptyChange(v)) return;
    if (v && !looksAsked(v)) askOrAnswer(v, () => askCard(qa.dataset.qask, v), () => answerQuestion(qa.dataset.qask, v), true);
    else if (v) askCard(qa.dataset.qask, v); else { toast("Type your question first, or tap Explain this.", "error"); inp.focus(); }
    return;
  }
  const mo = e.target.closest("[data-more]");
  if (mo) { const b = mo.previousElementSibling; b.classList.toggle("clamp"); mo.textContent = b.classList.contains("clamp") ? "Show more" : "Show less"; return; }
  const fc = e.target.closest("[data-fcopy]");
  if (fc) { const f = S.feed.find((x) => x.id === fc.dataset.fcopy); if (f) copyText(f.text + (answeredQ(f) ? "\n\nYour answer: " + answeredQ(f).answer : "")).then((ok) => { fc.textContent = ok ? "Copied" : "Couldn't copy"; setTimeout(() => { fc.textContent = "Copy"; }, 2000); }); return; }
  const fi = e.target.closest("[data-fi]");
  if (fi && fi.querySelector(".ft") && (e.target.closest(".fmore") || !selecting(fi) && !e.target.closest("a,button,textarea,input,details"))) {
    const open = UI.feedOpen || (UI.feedOpen = new Set()), now = fi.classList.toggle("open"), b = $(".fmore", fi);
    now ? open.add(fi.dataset.fi) : open.delete(fi.dataset.fi);
    if (b) { b.textContent = now ? "Show less" : "Show all"; b.setAttribute("aria-expanded", now); }
    return;
  }
  const sk = e.target.closest("[data-sort]");
  if (sk) { const k = sk.dataset.sort; UI.deptSort = { key: k, dir: UI.deptSort.key === k ? -UI.deptSort.dir : -1 }; render(); return; }
  const t = e.target.closest("[data-ff],[data-collapse],[data-agent],[data-act],[data-view],[data-answer],[data-task],[data-cancel],[data-dir],[data-file],[data-close],[data-openpath]");
  if (!t) return;
  if (t.dataset.openpath) { e.preventDefault(); e.stopPropagation(); const p = t.dataset.openpath; UI.filesPath = parentOf(p); UI.filePreview = p; UI.fileMode = null; goView("files"); return; }
  if (t.dataset.ff) { setFeedFilter(t.dataset.ff); renderFeed(); return; }
  if (t.dataset.collapse) { e.stopPropagation(); const id = t.dataset.collapse; UI.collapsed.has(id) ? UI.collapsed.delete(id) : UI.collapsed.add(id); render(); return; }
  if (t.dataset.close !== undefined) return closeModal();
  if (t.dataset.agent) return selectAgent(t.dataset.agent);
  if (t.dataset.act) return act(t.dataset.act);
  if (t.dataset.view) {
    UI.view = t.dataset.view;
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("on", b === t));
    ["org", "tasks", "messages", "inbox", "reports", "documents", "files", "gallery", "insights", "brain", "goals", "evals", "tables", "playbook", "import", "audit"].forEach((v) => { const el = $("#view-" + v); if (el) el.hidden = v !== UI.view; });
    $("#orgTools").hidden = UI.view !== "org";
    const more = $("#moreViews");
    if (more && $("#moreLabel")) {
      const secondary = more.contains(t);
      $("#moreLabel").textContent = secondary ? t.firstChild.textContent : "More";
      more.classList.toggle("active", secondary);
      if (secondary && more.open) more.querySelector("summary").focus();
      more.open = false;
    }
    if (UI.view === "files") renderFiles(); else if (UI.view === "playbook") renderPlaybook(); else if (UI.view === "import") renderImport();
    else if (UI.view === "brain") renderBrain();
    else if (UI.view === "goals") renderGoals();
    else if (UI.view === "inbox") renderInbox();
    else if (UI.view === "reports") window.wfReports.show();
    else if (UI.view === "documents") window.wfDocuments.show();
    else if (UI.view === "messages") window.wfChat.show();
    else if (UI.view === "evals") renderEvals();
    else if (UI.view === "tables") renderTables();
    else if (UI.view === "audit") renderAudit(); else if (UI.view === "gallery") renderGallery(true); else render();
    return;
  }
  if (t.dataset.answer) {
    const id = t.dataset.answer, v = t.closest(".q").querySelector("[data-qin]").value.trim();
    if ((S.questions[id]?.plan_for || S.questions[id]?.roadmap_for) && emptyChange(v)) return;
    if (v) askOrAnswer(v, () => askCard(id, v), () => answerQuestion(id, v));
    return;
  }
  if (t.dataset.cancel) { e.stopPropagation(); const why = prompt("Why cancel this task?"); if (why) post(`/api/tasks/${t.dataset.cancel}/cancel`, { text: why }); return; }
  if (t.dataset.task) {
    if (e.target.closest("details")) return;
    const focusTitle = e.target.closest(".tcard .tt");
    UI.openTask = UI.openTask === t.dataset.task ? null : t.dataset.task;
    render();
    if (focusTitle) document.querySelector(`.tcard[data-task="${CSS.escape(t.dataset.task)}"] .tt`)?.focus({ preventScroll: true });
    return;
  }
  if (t.dataset.dir) { UI.filesPath = t.dataset.dir; UI.filePreview = null; if (UI.fileMode === "edit") UI.fileMode = null; renderFiles(); return; }
  if (t.dataset.file) { UI.filePreview = t.dataset.file; renderFiles(); return; }
});
document.addEventListener("toggle", (e) => { if (e.target.classList && e.target.classList.contains("alumni")) UI.alumniOpen = e.target.open; }, true);
$("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") { if ($("#lhist") && $("#lhist").classList.contains("open")) closeLessonHistory(); else if ($("#modal").classList.contains("open")) closeModal(); else if (!$("#qpanel").hidden) closeQPanel(); else { UI.sel = null; render(); } } });
async function sendDirective() {
  const field = $("#dirText"), button = $("#dirSend"), plan = $("#dirPlan");
  const text = field.value.trim();
  if (button.disabled) return;
  if (!text) { field.focus(); return; }
  const company = UI.company;
  const target = $("#dirTarget");
  $("#dirReceipt").hidden = true;
  button.disabled = field.readOnly = target.disabled = plan.disabled = true;
  button.textContent = "Sending...";
  try {
    const sent = await post("/api/directives", { text, to_id: target.value || null, plan: plan.checked });
    if (company !== UI.company) return;
    field.value = ""; Drafts.clear("request");
    plan.checked = false;
    autogrow(field, 320);
    const owner = S.agents[sent.to_id]?.name;
    $("#dirReceipt span").textContent = owner ? `Sent to ${owner}.` : "Request sent.";
    $("#dirProgress").dataset.dtree = sent.id;
    $("#dirReceipt").hidden = false;
  } catch {
    // api() displays the error. Keep the draft and approval choice for retry.
  } finally {
    button.disabled = field.readOnly = target.disabled = plan.disabled = false;
    button.textContent = "Send";
    sendLabel();
  }
}
$("#dirDismiss").onclick = () => { $("#dirReceipt").hidden = true; };
$("#dirSend").onclick = sendDirective;
$("#dirText").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
    e.preventDefault();
    if (!e.repeat) sendDirective();
  }
});
document.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && e.target.dataset && e.target.dataset.qin) { e.preventDefault(); e.target.closest(".q").querySelector("[data-answer]").click(); } });
// The directive box grows as you type; the answer boxes too.
const autogrow = (el, max) => { el.style.height = "auto"; el.style.height = Math.min(el.scrollHeight + 2, max) + "px"; };
$("#dirText").addEventListener("input", (e) => autogrow(e.target, 320));
document.addEventListener("input", (e) => { if (e.target.dataset && (e.target.dataset.qin || e.target.dataset.ibtext !== undefined)) autogrow(e.target, 200); });
// Wider right panel, remembered on this device.
const setWide = (on) => { document.body.classList.toggle("wide-right", on); $("#wideBtn").classList.toggle("on", on); localStorage.setItem("wf.wide", on ? "1" : ""); };
$("#wideBtn").onclick = () => setWide(!document.body.classList.contains("wide-right"));
setWide(localStorage.getItem("wf.wide") === "1");
// The line above the updates: drag it (or use the arrow keys) to give them more or less room, remembered on this device.
// It's the most of the panel, in %, that the request box and questions may take; they scroll when they need more.
const SPLIT = 50;
function setSplit(pct, save) {
  const v = Number.isFinite(pct) ? Math.round(Math.min(85, Math.max(10, pct))) : SPLIT;
  $("#right").style.setProperty("--rtop", v + "%");
  $("#rsplit").setAttribute("aria-valuenow", v);
  if (save) localStorage.setItem("wf.split", v === SPLIT ? "" : v);
}
const splitAt = () => $("#rtop").getBoundingClientRect().height / $("#right").getBoundingClientRect().height * 100;
$("#rsplit").onpointerdown = (e) => {
  if (e.button) return;
  e.preventDefault();
  const bar = e.currentTarget, box = $("#right").getBoundingClientRect(), off = e.clientY - bar.getBoundingClientRect().top;
  bar.setPointerCapture(e.pointerId);
  bar.classList.add("on");
  bar.onpointermove = (m) => setSplit((m.clientY - off - box.top) / box.height * 100, true);
  bar.onpointerup = bar.onpointercancel = () => { bar.onpointermove = null; bar.classList.remove("on"); };
};
$("#rsplit").ondblclick = () => setSplit(SPLIT, true);
$("#rsplit").onkeydown = (e) => {
  const by = { ArrowUp: -5, ArrowDown: 5 }[e.key];
  if (by) { e.preventDefault(); setSplit(splitAt() + by, true); }
};
setSplit(parseFloat(localStorage.getItem("wf.split")));
$("#dirTarget").addEventListener("change", sendLabel);
function sendLabel() {
  const a = S.agents[$("#dirTarget").value];
  const hint = a?.role_tag === "comms" ? "The Chief of Staff will brief the right team." : "Your request goes directly to the selected leader.";
  if ($("#dirHint")) $("#dirHint").textContent = hint;
  $("#dirSend").title = "Send request (Ctrl or Command + Enter)";
}
// Zoom buttons (absent on a page cached from before they existed).
if ($("#orgZoomOut")) {
  $("#orgZoomOut").onclick = () => setOrgZoom(orgZoomNow() / 1.25);
  $("#orgZoomIn").onclick = () => setOrgZoom(orgZoomNow() * 1.25);
  $("#orgZoomPct").onclick = () => setOrgZoom(1);
  $("#orgZoomFit").onclick = () => { localStorage.setItem("wf.orgZoom", "fit"); fitOrg(); };
}
$("#expandAll").onclick = () => { UI.collapsed.clear(); UI.hideWorkers = false; $("#collapseWorkers").textContent = "Hide workers"; render(); };
$("#collapseWorkers").onclick = (e) => { UI.hideWorkers = !UI.hideWorkers; e.target.textContent = UI.hideWorkers ? "Show workers" : "Hide workers"; render(); };
$("#brainMode").onclick = async (e) => {
  const b = e.target.closest("[data-mode]"); if (!b || b.dataset.mode === brainMode()) return;
  try { const st = await post("/api/settings", { brain_mode: b.dataset.mode }); if (st && typeof st === "object" && "local_only" in st) { S.settings = { ...S.settings, ...st }; renderSettings(); } } catch {}
};
function budgetFields(tokens, period, cost) {
  return [
    { type: "info", text: "Covers everyone it applies to. At 80% you get an alert; at 100% they're all paused (open tasks wait) and you're asked whether to raise it. It starts again at zero each period. Only Claude counts; local brains are free. Blank = no budget." },
    { name: "tokens", type: "number", label: "Tokens", value: tokens || "" },
    { name: "period", type: "select", label: "Per", value: period || "total", options: [
      { value: "day", label: "Day" }, { value: "week", label: "Week" }, { value: "month", label: "Month" }, { value: "total", label: "Total (never resets)" }] },
    { name: "cost_usd", type: "text", label: "Dollar cap (optional; only an API key costs dollars)", value: cost || "", placeholder: "e.g. 25.00" }];
}
const budgetBody = (v) => ({ tokens: v.tokens ? parseInt(v.tokens) : null, period: v.period || "total", cost_usd: v.cost_usd ? parseFloat(v.cost_usd) : null });
$("#claudeMeter").onclick = () => { const cb = S.settings.company_budget || {}; form({ title: "Claude budgets", submit: "Save", fields: [
  { type: "info", text: "Daily Claude budget: when today's Claude usage (API + Claude Code, every business) reaches this, the company switches to local-only mode automatically. 0 = unlimited." },
  { name: "tokens", type: "number", label: "Tokens per day", value: S.settings.claude_daily_token_budget || 0 },
  { type: "info", text: `Company budget${cb.tokens || cb.cost_usd ? ` (${fmtTok(cb.used_tokens || 0)} used, ${Math.round(cb.pct || 0)}%)` : ""}: at 100% everyone in this business is paused until you raise it.` },
  ...budgetFields(cb.tokens, cb.period, cb.cost_usd).slice(1).map((f) => ({ ...f, name: "co_" + f.name, label: "Company: " + f.label }))],
  onSubmit: async (v) => {
    await post("/api/settings", { claude_daily_token_budget: parseInt(v.tokens || "0") || 0 });
    return post("/api/budget", budgetBody({ tokens: v.co_tokens, period: v.co_period, cost_usd: v.co_cost_usd }));
  } }); };
$("#planMeter").onclick = () => form({ title: "Claude plan limit", submit: "Save", fields: [
  { type: "info", text: "When your Claude subscription's 5-hour use reaches this %, Workforce switches to Local mode (switch back with the Auto button). The % includes everything on your account, not just Workforce. 0 = off." },
  { name: "pct", type: "number", label: "Switch to Local at (% of the 5-hour limit)", value: S.settings.claude_plan_local_pct || 0 }],
  onSubmit: (v) => post("/api/settings", { claude_plan_local_pct: parseFloat(v.pct || "0") || 0 }) });
$("#newDivision").onclick = () => form({ title: "New top-level leader", submit: "Hire", fields: [
  { type: "info", text: "Start a new division with its own head, or create a layer above your existing executives (hire here, then Move them under this leader)." },
  { name: "title", label: "Title", placeholder: "e.g. CEO, Chairman, Head of R&D Division" },
  { name: "tier", type: "select", label: "Tier", options: tierOptions("leader", true) },
  { name: "specialty", type: "textarea", label: "Mandate / charter" },
  { name: "first_task", type: "textarea", label: "First directive (optional)" }],
  onSubmit: (v) => post("/api/hire", { ...v, kind: "leader", parent_id: null }) });

// ---------------------------------------------------------------- businesses (switcher)
function switchCompany(id) {
  if (id && id === UI.company) { closeCoMenu(); return; }
  $("#fileHistory").close();
  $("#needsList").close();
  $("#answerReceipt").hidden = true;
  $("#dirReceipt").hidden = true;
  $("#answerRecord").close();
  $("#reviewNeeds").hidden = true;
  UI.company = id || null;
  if (id) localStorage.setItem("wf.company", id); else localStorage.removeItem("wf.company");
  Object.assign(S, freshState());
  renderUltra();
  Object.assign(UI, { sel: null, openTask: null, filesPath: ".", filePreview: null, fileMode: null, playbook: null,
                      seenFeed: new Set(), logRendered: { id: null, n: 0 }, ready: false, collapsed: new Set() });
  UI.auditAgent = ""; UI.auditAction = ""; UI.gal = { status: "", agent: "", task: "", images: false };
  closeLessonHistory(); closeCoMenu(); render();
  if (UI.view === "files") renderFiles(); else if (UI.view === "playbook") renderPlaybook(); else if (UI.view === "audit") renderAudit();
  else if (UI.view === "brain") renderBrain();
  else if (UI.view === "goals") renderGoals();
  else if (UI.view === "inbox") renderInbox();
  else if (UI.view === "evals") { UI.evalSet = null; renderEvals(); }
  else if (UI.view === "tables") { UI.tbl = null; UI.tblData = null; renderTables(); }
  else if (UI.view === "gallery") renderGallery(true);
  connect();
}
function coBadges(c) {
  if (c.archived) return `<span class="hint">archived</span>`;
  return [c.paused ? `<span class="cob paused" title="Nobody is working until you unpause it">paused</span>` : "",
          c.working ? `<span class="cob work" title="working now">${c.working} working</span>` : "",
          c.stuck ? `<span class="cob stuck" title="stuck">${c.stuck} stuck</span>` : "",
          c.questions ? `<span class="cob q" title="questions for you">${c.questions} ?</span>` : ""].join("");
}
const BRIEF_EVERY = { off: "off", "1h": "every hour", "2h": "every 2 hours", "4h": "every 4 hours", daily: "once a day" };
async function briefNow(btn) {
  btn.disabled = true; btn.textContent = "Writing…";
  const company = UI.company;
  try {
    const update = await post("/api/briefings/now");
    if (company !== UI.company) return;
    if (update?.kind === "briefing" && !S.feed.some((f) => f.id === update.id)) {
      S.feed.push(update);
      if (S.feed.length > 1000) S.feed.shift();
    }
    setFeedFilter("reports");
    UI.lastBrief = null;
    $("#feed").dataset.k = "";
    renderFeed();
    $("#feed").scrollTop = 0;
    if (isPhone()) $("#feed .latest")?.scrollIntoView({block: "nearest"});
  } catch { /* api() already showed why */ }
  finally { btn.disabled = false; btn.textContent = "Brief me now"; }
}
function renameCompany(c) {
  form({ title: "Rename business", fields: [{ name: "name", label: "Name", value: c.name || "" }],
    onSubmit: async (v) => { await post(`/api/companies/${encodeURIComponent(c.id)}/rename`, v); refreshCompanies(); } });
}
function deleteCompany(c) {
  form({ title: `Delete "${c.name}" for good?`, submit: "Delete for good", danger: true, fields: [
      { type: "info", text: `This deletes its staff, history and every file in ${c.workspace_path}. You can't undo it.` },
      { name: "name", label: `Type ${c.name} to confirm`, value: "" }],
    onSubmit: async (v) => {
      const r = await post(`/api/companies/${encodeURIComponent(c.id)}/delete`, v); await refreshCompanies();
      toast(r.kept ? `${c.name} is deleted. Some files are still in ${r.kept}` : `${c.name} is deleted.`, "report");
    } });
}
function renderCompanies() {
  const list = UI.companies || [], cur = list.find((c) => c.id === UI.company) || UI.companyMeta || {};
  const others = list.filter((c) => c.id !== cur.id && !c.archived);
  const alert = others.some((c) => c.stuck || c.questions);
  $("#coSwitch").innerHTML = `<span class="codot" style="background:${esc(cur.color || "#4f8cff")}"></span><span class="coname">${esc(cur.name || "…")}</span>${alert ? `<span class="coalert" title="Another business needs attention"></span>` : ""}<span class="caret">▾</span>`;
  renderPaused(cur);
  const menu = $("#coMenu");
  if (menu.hidden) return;
  const active = list.filter((c) => !c.archived), archived = list.filter((c) => c.archived);
  const all = allPause(active);
  menu.innerHTML = `<div class="cohead">Your businesses</div>
    ${all.pause || all.resume || ultraOn() ? `<div class="corow">${all.pause ? pauseAllButton("pause", "small") : ""}${all.resume ? pauseAllButton("resume", "small") : ""}${ultraOn() ? `<button class="btn small" data-ultraoff>Ultra off for all</button>` : ""}</div>` : ""}
    ${active.map((c) => `<div class="corow"><button class="coitem ${c.id === cur.id ? "on" : ""}" data-co="${esc(c.id)}"><span class="codot" style="background:${esc(c.color)}"></span>
      <span class="coname">${esc(c.name)}</span><span class="cobs">${coBadges(c)}</span><span class="hint">${c.staff ?? 0} staff</span></button>
      <button class="btn small" data-copause="${esc(c.id)}" aria-label="${c.paused ? "Unpause" : "Pause"} ${esc(c.name)}">${c.paused ? "▶ Unpause" : "⏸ Pause"}</button></div>`).join("")}
    <div class="cosep"></div>
    <button class="coitem" data-coact="new">+ New business</button>
    <button class="coitem" data-coact="template">New business from template…</button>
    <button class="coitem" data-coact="briefings">Briefings from "${esc(cur.name || "")}": ${esc(BRIEF_EVERY[S.settings.briefings_every] || "…")}</button>
    <button class="coitem" data-coact="rename">Rename "${esc(cur.name || "")}"</button>
    <button class="coitem" data-coact="export">Export "${esc(cur.name || "")}" as template</button>
    ${active.length > 1 ? `<button class="coitem danger" data-coact="archive">Archive "${esc(cur.name || "")}"</button>` : ""}
    ${archived.length ? `<div class="cosep"></div><div class="cohead">Archived</div>${archived.map((c) => `<div class="coitem dim"><span class="codot" style="background:${esc(c.color)}"></span>
      <span class="coname">${esc(c.name)}</span><button class="btn small" data-corestore="${esc(c.id)}">Restore</button>
      <button class="btn small" data-corename="${esc(c.id)}" aria-label="Rename ${esc(c.name)}">Rename</button><button class="btn small danger" data-codelete="${esc(c.id)}" aria-label="Delete ${esc(c.name)}">Delete</button></div>`).join("")}` : ""}`;
}
// What Pause all and Resume all would do now, as numbers of businesses. Resume all starts only what Pause all stopped: a
// business you paused by itself stays paused.
function allPause(list) {
  const active = (list || []).filter((c) => !c.archived);
  return {pause: active.filter((c) => !c.paused).length, resume: active.filter((c) => c.paused && c.paused_by_all).length};
}
function pauseAllButton(what, cls) {
  return `<button class="btn ${cls}" data-pauseall="${what}"${UI.pausing ? " disabled" : ""}>${what === "resume" ? "▶ Resume all" : "⏸ Pause all"}</button>`;
}
async function togglePauseAll(what) {
  if (UI.pausing) return;
  UI.pausing = "*"; renderCompanies();
  try {
    const r = await post(what === "resume" ? "/api/resume-all" : "/api/pause-all");
    UI.companies = r.companies;
    const n = `${r.changed} business${r.changed === 1 ? "" : "es"}`;
    toast(r.failed.length ? `This didn't work for ${r.failed.join(", ")}. Try their own button.` :
      what === "resume" ? `${n} working again.` : `${n} paused, until you press Resume all. Your messages wait until then.`,
      r.failed.length ? "alert" : "report");
  } catch (e) { /* api() already showed why */ }
  UI.pausing = null;
  await refreshCompanies();
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-pauseall]");
  if (b) togglePauseAll(b.dataset.pauseall);
});
function renderPaused(cur) {
  window.updateAllCount?.();
  const btn = $("#coPause"), bar = $("#pausedBar"), busy = !!UI.pausing;
  if (!btn || !bar || !cur.id) return;
  btn.hidden = false; btn.disabled = busy;
  btn.innerHTML = busy ? "…" : cur.paused ? `▶<span class="lbl"> Unpause</span>` : `⏸<span class="lbl"> Pause</span>`;
  btn.setAttribute("aria-label", cur.paused ? "Unpause" : "Pause");
  btn.title = cur.paused ? `Start "${cur.name}" working again` : `Stop everyone in "${cur.name}" until you unpause it`;
  bar.hidden = !cur.paused;
  renderFinishedWork();
  document.body.classList.toggle("co-paused", !!cur.paused);
  const html = cur.paused ? `<b>⏸ ${esc(cur.name)} is paused.</b> <span>Nobody is working. You can still send messages: they wait until you unpause.</span> ${cur.paused_by_all ? pauseAllButton("resume", "primary") + " " : ""}<button class="btn${cur.paused_by_all ? "" : " primary"}" data-copause="${esc(cur.id)}"${busy ? " disabled" : ""}>▶ Unpause${cur.paused_by_all ? " only this one" : ""}</button>` : "";
  if (bar.dataset.html !== html) { bar.dataset.html = html; bar.innerHTML = html; }   // redrawn only when it changes, so a click always lands
}
async function togglePause(id) {
  const c = (UI.companies || []).find((x) => x.id === id);
  if (!c || UI.pausing) return;
  UI.pausing = id; renderCompanies();
  try {
    const r = await post(`/api/companies/${encodeURIComponent(id)}/${c.paused ? "unpause" : "pause"}`);
    c.paused = r.paused;
    toast(r.paused ? `${c.name} is paused. It stays paused, even if you restart Workforce, until you unpause it.`
                   : `${c.name} is working again.`, "report");
  } catch (e) { /* api() already showed why */ }
  UI.pausing = null;
  await refreshCompanies();
}
$("#briefNow").onclick = (e) => briefNow(e.currentTarget);
$("#coPause").onclick = () => togglePause(UI.company);
$("#pausedBar").addEventListener("click", (e) => { const b = e.target.closest("[data-copause]"); if (b) togglePause(b.dataset.copause); });
function closeCoMenu() { $("#coMenu").hidden = true; }
async function refreshCompanies() {
  try {
    const r = await fetch("/api/companies", { headers: coHeaders() }).then((x) => x.json());
    UI.companies = r.companies || []; renderCompanies();
  } catch {}
}
$("#coSwitch").onclick = (e) => { e.stopPropagation(); const m = $("#coMenu"); m.hidden = !m.hidden; if (!m.hidden) { renderCompanies(); refreshCompanies(); } };
document.addEventListener("click", (e) => { if (!e.target.closest("#coMenu,#coSwitch")) closeCoMenu(); });
$("#coMenu").addEventListener("click", async (e) => {
  const t = e.target.closest("[data-pauseall],[data-ultraoff],[data-co],[data-coact],[data-corestore],[data-copause],[data-corename],[data-codelete]"); if (!t) return;
  e.stopPropagation();
  if ("ultraoff" in t.dataset) return ultraOffAll();
  if ("pauseall" in t.dataset) return togglePauseAll(t.dataset.pauseall);
  if (t.dataset.copause) return togglePause(t.dataset.copause);
  if (t.dataset.co) return switchCompany(t.dataset.co);
  if (t.dataset.corestore) { await post(`/api/companies/${encodeURIComponent(t.dataset.corestore)}/restore`); await refreshCompanies(); return switchCompany(t.dataset.corestore); }
  const cur = (UI.companies || []).find((c) => c.id === UI.company) || {};
  closeCoMenu();
  const old = (UI.companies || []).find((c) => c.id === (t.dataset.corename || t.dataset.codelete));
  if (old) return t.dataset.corename ? renameCompany(old) : deleteCompany(old);
  if (t.dataset.coact === "new") form({ title: "New business", submit: "Create", fields: [
      { type: "info", text: "A separate company with its own CEO, Chief of Staff, staff and files. All your businesses share your GPUs and Claude budget." },
      { name: "name", label: "Business name (required)", placeholder: "e.g. Bike Shop" },
      { name: "brief", type: "textarea", label: "What should your team do first? (optional)", placeholder: "Create a website where customers can book bike repairs." },
      { type: "info", text: "Say what you want in a sentence. Staff look into it first, then bring you options to choose from. Leave it blank to create the business without starting work." },
      { name: "skip_questions", type: "checkbox", label: "Skip the options, just start" }],
    onSubmit: async (v) => { const c = await post("/api/companies", v); await refreshCompanies(); switchCompany(c.id); toast(`Started ${c.name}.`, "report"); } });
  else if (t.dataset.coact === "export") form({ title: `Export "${cur.name}" as a template`, submit: "Download .zip", fields: [
      { type: "info", text: "A .zip with the org chart (titles, tiers, specialties, coaching notes, notebooks), routines, team budgets and the playbook. No tasks, history, token counts or keys: anything that looks like a key is replaced with [REDACTED]." },
      { name: "include_files", type: "checkbox", label: "Include workspace files (skips files over 20 MB and secret-looking files like .env)" }],
    onSubmit: async (v) => {
      const a = document.createElement("a");
      a.href = `/api/companies/${encodeURIComponent(cur.id)}/export${v.include_files ? "?include_files=1" : ""}`;
      a.download = ""; document.body.appendChild(a); a.click(); a.remove();
      toast("Exporting the template: your browser saves the .zip.", "report");
    } });
  else if (t.dataset.coact === "template") form({ title: "New business from template", submit: "Create", fields: [
      { type: "info", text: "Pick a template .zip exported from Workforce. It becomes a new business with the same staff, coaching notes, routines and playbook. Everyone starts paused: press Resume on the people you want working." },
      { name: "file", type: "file", label: "Template (.zip)" },
      { name: "name", label: "Name (optional: blank gives \"<name> (copy)\")", placeholder: "e.g. Coloring Books 2" }],
    onSubmit: async (v) => {
      const input = $('#modal input[name="file"]');
      const file = input && input.files ? input.files[0] : null;
      if (!file) { toast("Pick a template .zip first.", "error"); throw new Error("no file"); }
      const fd = new FormData(); fd.append("file", file); if (v.name) fd.append("name", v.name);
      let c;
      try {
        const r = await fetch("/api/companies/import", { method: "POST", headers: coHeaders(), body: fd });
        c = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(c.detail || r.statusText);
      } catch (e) { toast(e.message, "error"); throw e; }
      await refreshCompanies(); switchCompany(c.id);
      toast(`Started ${c.name} from the template. Everyone is paused: press Resume to start.`, "report");
    } });
  else if (t.dataset.coact === "briefings") form({ title: `Briefings from "${cur.name}"`, submit: "Save", fields: [
      { type: "info", text: "A short update in the feed and on your phone: what's done, what's being worked on and what's next. Only while there is work and something has changed." },
      { name: "every", type: "select", label: "How often", value: S.settings.briefings_every, options: Object.entries(BRIEF_EVERY).map(([value, l]) => ({ value, label: l[0].toUpperCase() + l.slice(1) })) }],
    onSubmit: (v) => post("/api/briefings", v) });
  else if (t.dataset.coact === "rename") renameCompany(cur);
  else if (t.dataset.coact === "archive") form({ title: `Archive "${cur.name}"?`, submit: "Archive", danger: true, fields: [
      { type: "info", text: "Its staff stop working and its files stay where they are. You can restore it from this menu any time." }],
    onSubmit: async () => { await post(`/api/companies/${encodeURIComponent(cur.id)}/archive`); await refreshCompanies(); switchCompany(null); } });
});
setInterval(refreshCompanies, 5000);

setInterval(() => { document.querySelectorAll("[data-ago]").forEach((el) => (el.textContent = ago(+el.dataset.ago))); }, 1000);
setInterval(() => { if (UI.view === "files" && !UI.filePreview && !UI.fileMode && !UI.dragging) renderFiles(); }, 5000);
setInterval(renderMeters, 60000);
setInterval(() => { if (UI.view === "playbook") renderPlaybook(); }, 10000);
setInterval(() => { if (UI.view === "audit") renderAudit(); }, 10000);
setInterval(() => {   // not while a picture or preview is open
  const lb = $("#lightbox"), md = $("#modal");
  if (UI.view === "gallery" && (!lb || lb.hidden) && !(md && md.classList.contains("open"))) renderGallery();
}, 15000);
function setOrgMetrics(show) {
  $("#view-org").classList.toggle("showMetrics", show);
  $("#showMetrics")?.setAttribute("aria-pressed", String(show));
  fitOrg();
}
setOrgMetrics(localStorage.getItem("wf.orgMetrics") === "1");
if ($("#showMetrics")) $("#showMetrics").onclick = () => {
  const show = !$("#view-org").classList.contains("showMetrics");
  localStorage.setItem("wf.orgMetrics", show ? "1" : "0");
  setOrgMetrics(show);
};
$("#colorBy").onchange = (e) => { UI.colorBy = e.target.value; render(); };


// ---------------------------------------------------------------- metrics & colour coding
const BAND = { green: "#2fbf71", amber: "#f2a93b", red: "#f05252", none: "#3b4558" };
const STATUS_C = { idle: "#64748b", thinking: "#4c8dff", acting: "#2fbf71", waiting: "#f2a93b", blocked: "#a77bf3", paused: "#94a3b8", error: "#f05252", fired: "#3b4250" };
const fmtPct = (v) => v == null ? "—" : Math.round(v) + "%";
const fmtDur = (s) => s == null ? "—" : s < 60 ? Math.round(s) + "s" : s < 3600 ? Math.round(s / 60) + "m" : (s / 3600).toFixed(1) + "h";
const successBand = (v) => v == null ? "none" : v >= 90 ? "green" : v >= 70 ? "amber" : "red";
function seq(v) { // 0..1 -> dim slate to bright blue (sequential, one hue)
  const t = Math.max(0, Math.min(1, v || 0));
  const l = 28 + t * 34, s = 25 + t * 65;
  return `hsl(218 ${s}% ${l}%)`;
}
function maxTokens() { return Math.max(1, ...Object.values(S.agents).filter(alive).map((a) => a.tokens_in + a.tokens_out)); }
function colorFor(a, m) {
  switch (UI.colorBy) {
    case "health": return BAND[m.health_band || "none"];
    case "utilization": return m.utilization_pct == null ? BAND.none : seq(m.utilization_pct / 100);
    case "success": return BAND[successBand(m.success_pct)];
    case "cost": { const t = (a.tokens_in + a.tokens_out) / maxTokens(); return `hsl(36 ${30 + t * 60}% ${26 + t * 34}%)`; }
    default: return a.stuck ? "#f05252" : STATUS_C[a.status] || "#64748b";
  }
}
function legend() {
  const items = {
    status: [["thinking", STATUS_C.thinking], ["acting", STATUS_C.acting], ["waiting", STATUS_C.waiting], ["blocked", STATUS_C.blocked], ["idle", STATUS_C.idle], ["error / stuck", STATUS_C.error]],
    health: [["healthy ≥75", BAND.green], ["watch 50–74", BAND.amber], ["at risk <50", BAND.red]],
    utilization: [["0%", seq(0)], ["50%", seq(0.5)], ["100% busy (last 10 min)", seq(1)]],
    success: [["≥90% tasks ok", BAND.green], ["70–89%", BAND.amber], ["<70%", BAND.red], ["no finished tasks", BAND.none]],
    cost: [["few tokens", "hsl(36 30% 26%)"], ["most tokens", "hsl(36 90% 60%)"]],
  }[UI.colorBy];
  return `<div class="legend"><span class="section-h">Colour = ${esc($("#colorBy").selectedOptions[0].textContent)}</span>${items.map(([l, c]) => `<span class="lg"><i style="background:${c}"></i>${esc(l)}</span>`).join("")}</div>`;
}
function kpiRow(m) {
  if (!m || m.health == null) return "";
  return `<div class="kpis">
    <span class="kpi b-${m.health_band}" title="Health score (0–100): drops when stuck, failing or erroring">♥ ${m.health}</span>
    <span class="kpi" title="Busy share of the last 10 minutes">⚡ ${fmtPct(m.utilization_pct)}</span>
    <span class="kpi b-${successBand(m.success_pct)}" title="Tasks succeeded / finished">✓ ${fmtPct(m.success_pct)}</span>
    ${m.avg_task_s != null ? `<span class="kpi" title="Average task time">⏱ ${fmtDur(m.avg_task_s)}</span>` : ""}
  </div><div class="ubar" title="Utilization ${fmtPct(m.utilization_pct)}"><i style="width:${m.utilization_pct || 0}%"></i></div>`;
}
function rollup(d) {
  return `<div class="rollup" title="Whole department (everyone below, incl. this leader)"><i class="bd" style="background:${BAND[d.band]}"></i>
    ${d.headcount} staff · ${fmtPct(d.busy_pct)} busy · ${fmtPct(d.success_pct)} ok · ${d.open} open${d.stuck ? ` · <b class="red">${d.stuck} stuck</b>` : ""}</div>`;
}
function perfBlock(a) {
  const m = S.metrics.agents[a.id]; if (!m) return "";
  const d = a.kind === "leader" ? S.metrics.departments.find((x) => x.id === a.id) : null;
  const tile = (label, val, bandName, sub) => `<div class="tile b-${bandName || "none"}"><div class="tv">${val}</div><div class="tl">${label}</div>${sub ? `<div class="ts">${sub}</div>` : ""}</div>`;
  return `<div><div class="section-h">Performance</div><div class="tiles sm" style="margin-top:6px">
    ${tile("Health", m.health == null ? "—" : m.health, m.health_band)}
    ${tile("Busy (10 min)", fmtPct(m.utilization_pct), null, "lifetime " + fmtPct(m.lifetime_busy_pct))}
    ${tile("Success", fmtPct(m.success_pct), successBand(m.success_pct), `${m.tasks_done} ok · ${m.tasks_failed} failed`)}
    ${tile("Avg task", fmtDur(m.avg_task_s))}
  </div>
  ${d ? `<div class="tiles sm" style="margin-top:6px">
    ${tile("Dept health", d.health == null ? "—" : d.health, d.band, d.headcount + " staff")}
    ${tile("Dept busy", fmtPct(d.busy_pct))}
    ${tile("Dept success", fmtPct(d.success_pct), successBand(d.success_pct), `${d.done} done · ${d.failed} failed`)}
    ${tile("Open / per hr", d.open + " / " + d.throughput_per_hr)}
  </div>` : ""}</div>`;
}

// ---------------------------------------------------------------- insights tab
function bar(p, color) { return `<span class="hbar"><i style="width:${Math.max(0, Math.min(100, p || 0))}%;${color ? "background:" + color : ""}"></i></span>`; }
function splitBar(paid, local) {
  const t = paid + local; if (!t) return `<span class="hbar"></span>`;
  return `<span class="hbar split" title="${fmtTok(paid)} paid · ${fmtTok(local)} local"><i class="paid" style="width:${100 * paid / t}%"></i><i class="local" style="width:${100 * local / t}%"></i></span>`;
}
function renderInsights() {
  const M = S.metrics, c = M.company || {};
  const kpi = (label, val, bandName, sub) => `<div class="tile b-${bandName || "none"}"><div class="tv">${val}</div><div class="tl">${label}</div>${sub ? `<div class="ts">${sub}</div>` : ""}</div>`;
  const budget = c.claude_budget;
  const tiles = `<div class="tiles">
    ${kpi("Company health", c.health == null ? "—" : c.health, c.band)}
    ${kpi("Staff", c.staff ?? 0, null, `${c.leaders || 0} leaders · ${c.workers || 0} workers · ${c.fired || 0} fired`)}
    ${kpi("Busy (10 min)", fmtPct(c.busy_pct))}
    ${kpi("Task success", fmtPct(c.success_pct), successBand(c.success_pct), `${c.done_tasks || 0} done · ${c.failed_tasks || 0} failed`)}
    ${kpi("Open tasks", c.open_tasks ?? 0, null, `${c.open_directives || 0} open directives`)}
    ${kpi("Stuck", c.stuck ?? 0, c.stuck ? "red" : "green")}
    ${kpi("Claude today", fmtTok(c.claude_tokens_today || 0), budget && c.claude_tokens_today >= budget ? "red" : budget && c.claude_tokens_today >= budget * 0.8 ? "amber" : null,
          budget ? `of ${fmtTok(budget)} budget ${bar(100 * c.claude_tokens_today / budget, c.claude_tokens_today >= budget * 0.8 ? BAND.amber : null)}` : "no daily budget")}
    ${kpi("Local share", fmtPct(c.local_share_pct), c.local_share_pct >= 50 ? "green" : null, "of all tokens run free/local")}
  </div>`;

  let deps = [...(M.departments || [])];
  const sk = UI.deptSort.key;
  if (sk) deps.sort((a, b) => ((a[sk] ?? -1) > (b[sk] ?? -1) ? 1 : (a[sk] ?? -1) < (b[sk] ?? -1) ? -1 : 0) * UI.deptSort.dir);
  const th = (k, l) => `<th data-sort="${k}" class="${UI.deptSort.key === k ? "sorted" : ""}">${l}${UI.deptSort.key === k ? (UI.deptSort.dir > 0 ? " ▲" : " ▼") : ""}</th>`;
  const depTable = `<table class="grid"><thead><tr>${th("name", "Department")}${th("health", "Health")}${th("headcount", "Staff")}${th("busy_pct", "Busy")}${th("success_pct", "Success")}${th("open", "Open")}${th("done", "Done")}${th("failed", "Failed")}${th("throughput_per_hr", "Done/hr")}${th("tokens", "Tokens (paid | local)")}${th("stuck", "Stuck")}</tr></thead><tbody>
    ${deps.map((d) => `<tr data-agent="${d.id}">
      <td><span style="padding-left:${sk ? 0 : d.depth * 16}px"></span><i class="bd" style="background:${BAND[d.band]}"></i><b>${esc(d.title)}</b> <span class="muted">${esc(d.name)}</span></td>
      <td><span class="kpi b-${d.band}">${d.health ?? "—"}</span></td>
      <td>${d.headcount} <span class="muted">(${d.leaders}L/${d.workers}W)</span></td>
      <td>${bar(d.busy_pct)} ${fmtPct(d.busy_pct)}</td>
      <td><span class="kpi b-${successBand(d.success_pct)}">${fmtPct(d.success_pct)}</span></td>
      <td>${d.open}</td><td>${d.done}</td><td class="${d.failed ? "red" : ""}">${d.failed}</td><td>${d.throughput_per_hr}</td>
      <td>${splitBar(d.tokens_paid, d.tokens_local)} ${fmtTok(d.tokens)}</td>
      <td class="${d.stuck ? "red" : ""}">${d.stuck}</td></tr>`).join("") || `<tr><td colspan="11" class="muted">No departments yet.</td></tr>`}
  </tbody></table>`;

  const dirs = (M.directives || []).map((d) => `<div class="dirrow" data-dtree="${esc(d.id)}" title="Click to see its task tree">
      <div class="dt"><span class="badge ${d.status === "closed" ? "ok" : ""}">${d.status === "closed" ? "✓ closed" : "open"}</span> ${esc(d.text.length > 140 ? d.text.slice(0, 140) + "…" : d.text)}</div>
      <div class="dm">${bar(d.progress_pct, d.status === "closed" ? BAND.green : null)} <b>${Math.round(d.progress_pct)}%</b>
        <span class="muted">${d.done}/${d.tasks} tasks${d.failed ? ` · <span class="red">${d.failed} failed</span>` : ""}${d.open ? ` · ${d.open} open` : ""} · ${fmtDur(d.age_s)} · owner ${esc(nameOf(d.owner))}${d.origin_id ? (String(d.origin_id).startsWith("dr_") ? " · refined from your request" : " · via " + esc(nameOf(d.origin_id))) : ""}</span></div></div>`).join("")
    || `<div class="muted">No directives yet.</div>`;

  const tiers = `<table class="grid"><thead><tr><th>Tier</th><th>Cost</th><th>Staff</th><th>Tokens</th><th>Done</th><th>Failed</th><th>Success</th></tr></thead><tbody>
    ${(M.tiers || []).filter((t) => t.headcount || t.tokens || t.done || t.failed).map((t) => `<tr><td><b>${esc(displayModel(t.tier))}</b> <span class="muted">${esc(t.label)}</span></td>
      <td><span class="badge ${t.paid ? "paid" : "free"}">${t.paid ? "paid" : "free"}</span></td><td>${t.headcount}</td><td>${fmtTok(t.tokens)}</td><td>${t.done}</td><td>${t.failed}</td>
      <td><span class="kpi b-${successBand(t.success_pct)}">${fmtPct(t.success_pct)}</span></td></tr>`).join("") || `<tr><td colspan="7" class="muted">No activity yet.</td></tr>`}
  </tbody></table>`;

  const am = Object.values(M.agents || {}).filter((m) => m.alive);
  const row = (m, extra) => `<tr data-agent="${m.id}"><td><i class="bd" style="background:${BAND[m.health_band]}"></i>${esc(m.name)} <span class="muted">${esc((S.agents[m.id] || {}).title || "")}</span></td><td>${esc(displayModel(m.tier))}</td>${extra}</tr>`;
  const top = [...am].sort((a, b) => b.tasks_done - a.tasks_done).slice(0, 8);
  const worst = [...am].filter((m) => m.health != null).sort((a, b) => a.health - b.health).slice(0, 8);
  const boards = `<div class="two">
    <div><h4 class="section-h">Top performers (tasks done)</h4><table class="grid"><thead><tr><th>Agent</th><th>Tier</th><th>Done</th><th>Success</th><th>Avg</th></tr></thead><tbody>
      ${top.map((m) => row(m, `<td>${m.tasks_done}</td><td>${fmtPct(m.success_pct)}</td><td>${fmtDur(m.avg_task_s)}</td>`)).join("")}</tbody></table></div>
    <div><h4 class="section-h">Needs attention (lowest health)</h4><table class="grid"><thead><tr><th>Agent</th><th>Tier</th><th>Health</th><th>Stuck×</th><th>Failed</th></tr></thead><tbody>
      ${worst.map((m) => row(m, `<td><span class="kpi b-${m.health_band}">${m.health}</span></td><td>${m.times_stuck}</td><td>${m.tasks_failed}</td>`)).join("")}</tbody></table></div>
  </div>`;

  const html = `<div class="insights">${tiles}
    <section><h3 class="section-h">Departments <span class="muted">· click a column to sort, a row to open the leader</span></h3>${depTable}</section>
    <section><h3 class="section-h">Directives</h3>${dirs}</section>
    ${boards}
    <section><h3 class="section-h">Tiers</h3>${tiers}</section></div>`;
  const view = $("#view-insights");
  if (!$("#advisor", view)) {
    view.innerHTML = `<section class="advisor" id="advisor"><h3 class="section-h">Model advisor <span class="muted">· which local agents and models can do this, and when Claude is worth it</span></h3>
      <div class="arow"><input id="advTask" placeholder="What do you want done? e.g. build a landing page with a hero image"><button class="btn primary" id="advAsk">Ask</button></div>
      <div id="advOut"><div class="muted">Checking capacity…</div></div></section><div id="insightsBody"></div>`;
    $("#advAsk").onclick = () => askAdvisor($("#advTask").value.trim());
    $("#advTask").addEventListener("keydown", (e) => { if (e.key === "Enter") askAdvisor($("#advTask").value.trim()); });
    askAdvisor("");
  }
  const el = $("#insightsBody");
  if (el.dataset.h !== html) { el.innerHTML = html; el.dataset.h = html; }
}
async function askAdvisor(task) {
  const out = $("#advOut"); if (!out) return;
  if (task) out.innerHTML = `<div class="muted">Thinking about "${esc(task)}"…</div>`;
  let r;
  try {
    const res = await fetch(co("/api/recommend?task=" + encodeURIComponent(task || "")));
    if (!res.ok) { out.innerHTML = `<div class="muted">Advisor not available yet (${res.status}).</div>`; return; }
    r = await res.json();
  } catch (e) { out.innerHTML = `<div class="muted">Advisor unreachable.</div>`; return; }
  const cap = r.capacity || {};
  const dot = (up) => `<span class="hdot ${up === true ? "up" : up === false ? "down" : "unk"}"></span>`;
  const machines = [...(cap.ollama || []).map((h) => `<span class="capchip">${dot(h.up)}${esc(h.name)} · Ollama · ${(h.models || []).length} model${(h.models || []).length === 1 ? "" : "s"}</span>`),
    ...(cap.comfyui || []).map((h) => `<span class="capchip">${dot(h.up)}${esc(h.name)} · ComfyUI${h.gpu ? " · " + esc(h.gpu) : ""}</span>`)];
  const agents = Object.entries(cap.agents || {}).map(([n, ok]) => `<span class="capchip ${ok ? "ok" : "no"}">${ok ? "✓" : "✗"} ${esc(n)}</span>`);
  const ready = [`<span class="capchip ${cap.claude_api || cap.claude_login ? "ok" : "no"}">${cap.claude_api || cap.claude_login ? "✓" : "✗"} ${cap.claude_login && !cap.claude_api ? "Claude (subscription)" : "Claude API"}</span>`,
    `<span class="capchip ${cap.claude_code ? "ok" : "no"}">${cap.claude_code ? "✓" : "✗"} Claude Code</span>`];
  const tierCell = (t, cloud) => t ? `<span class="prov ${cloud ? "anthropic" : "ollama"}">${esc(t)}</span>` : `<span class="muted">—</span>`;
  const recs = (r.recommendations || []).length ? `<table class="grid"><thead><tr><th>Work</th><th>Local pick</th><th>Cloud pick</th><th>Advice</th></tr></thead><tbody>
    ${r.recommendations.map((x) => `<tr><td><b>${esc(x.category)}</b></td><td>${tierCell(x.local, false)}</td><td>${tierCell(x.cloud, true)}</td><td>${esc(x.advice)}</td></tr>`).join("")}</tbody></table>` : "";
  const tiers = (r.tiers || []).length ? `<details class="tierready"><summary>Tier readiness (${r.tiers.filter((t) => t.ready).length}/${r.tiers.length} ready)</summary>
    <table class="grid"><thead><tr><th>Tier</th><th>Label</th><th>Cost</th><th>Ready</th><th>Why</th></tr></thead><tbody>
    ${r.tiers.map((t) => `<tr><td><b>${esc(displayModel(t.tier))}</b></td><td>${esc(t.label || "")}</td><td><span class="badge ${t.paid ? "paid" : "free"}">${t.paid ? "paid" : "free"}</span></td>
      <td class="${t.ready ? "" : "red"}">${t.ready ? "✓" : "✗"}</td><td class="muted">${esc(t.why || "")}</td></tr>`).join("")}</tbody></table></details>` : "";
  out.innerHTML = `${r.summary ? `<div class="advsum"><span class="badge">${esc(r.mode || brainMode())} mode</span> ${esc(r.summary)}</div>` : ""}
    <div class="capstrip"><span class="section-h">Capacity</span>${machines.join("") || `<span class="muted">no GPU machines configured</span>`}${agents.join("")}${ready.join("")}</div>
    ${recs}${tiers}`;
}

// ---------------------------------------------------------------- playbook tab
const sharedKey = (t) => String(t || "").trim().split(/\s+/).join(" ").toLowerCase().replace(/\.+$/, "");
function sharedCard(e) {
  const sug = e.status === "suggested";
  return `<div class="bfact${sug ? " sug" : ""}"><div class="bt">${esc(e.text)}</div>
    <div class="bm"><span class="badge">${esc(e.topic)}</span><span>${esc([e.company, e.by === "human" ? "" : e.by].filter(Boolean).join(" · "))} · ${ago(e.ts)} ago${(e.triggers || []).length ? ` · when: ${esc(e.triggers.join(", "))}` : ""}</span>
      <span class="bacts">${sug ? `<button class="btn small primary" data-shact="approve" data-shid="${esc(e.id)}">Approve</button>` : ""}
      <button class="chip" data-shact="edit" data-shid="${esc(e.id)}">Edit</button><button class="chip" data-shact="${sug ? "decline" : "retire"}" data-shid="${esc(e.id)}">${sug ? "No thanks" : "Stop sharing"}</button></span></div></div>`;
}
function sharedBlock(list) {
  const sug = list.filter((e) => e.status === "suggested").sort((a, b) => b.ts - a.ts);
  const active = list.filter((e) => e.status === "active").sort((a, b) => b.ts - a.ts);
  const facts = active.filter(e => e.topic === "this computer");
  const live = active.filter(e => e.topic !== "this computer");
  return `${sug.length ? `<section><h3 class="section-h">Suggested for all your businesses <span class="muted">· not shared until you approve</span></h3>${sug.map(sharedCard).join("")}</section>` : ""}
    ${facts.length ? `<section><h3 class="section-h">About this computer</h3>${facts.map(sharedCard).join("")}</section>` : ""}
    <section><h3 class="section-h">Shared by all your businesses <span class="muted">· ${live.length}</span></h3>${live.map(sharedCard).join("") || `<p class="muted">Nothing shared yet. Press Share on a lesson below to give it to every business, new ones too.</p>`}</section>`;
}
function findingCard(item) {
  const tool = item.kind === "tool";
  let link = "";
  if (tool) {
    try {
      const url = new URL(item.link);
      if (["http:", "https:"].includes(url.protocol) && !url.username && !url.password) {
        link = `<a href="${esc(url.href)}" target="_blank" rel="noopener noreferrer">${esc(url.host)}</a>`;
      }
    } catch { /* A bad link need not hide the finding. */ }
  }
  return `<article class="bfact" style="overflow-wrap:anywhere">
    <div class="bt"><strong>${esc(item.name)}</strong>${tool && item.use ? " · " + esc(item.use) : ""}</div>
    <div class="bt">${esc(item.why)}</div>
    <div class="bm">${tool ? `<span class="badge">${esc(item.verdict)}</span> ${esc(item.licence)} ${link}` : ""}
      <span class="bacts"><button class="btn small" data-remove-finding="${esc(item.id)}" aria-label="Remove ${esc(item.name)}">Remove</button></span>
    </div></article>`;
}
let playbookRequest = 0;
async function renderPlaybook() {
  const el = $("#view-playbook");
  const request = ++playbookRequest, company = UI.company;
  const read = path => fetch(path, { headers: coHeaders() }).then(r => r.ok ? r.json() : null).catch(() => null);
  const [pb, found] = await Promise.all([read("/api/playbook"), read("/api/found-tools")]);
  if (request !== playbookRequest || company !== UI.company) return;
  const findings = Array.isArray(found?.tools) ? found.tools : null;
  const limit = UI.findingsLimit || 6;
  if (!pb) { el.innerHTML = `<div class="empty">Playbook not available yet.</div>`; return; }
  if (!$("#pbForm", el)) {
    el.innerHTML = `<form class="pbform" id="pbForm"><span class="section-h">Add a lesson</span>
      <input id="pbTopic" placeholder="Topic, e.g. boss preferences"><input id="pbText" placeholder="What should everyone know?">
      <input id="pbTriggers" placeholder="Triggers (optional): png, comfyui" title="Words that bring this lesson up. With triggers it's shown only when one appears in a task or a leader's events; blank = shown by relevance as before.">
      <button class="btn primary">Add</button></form><div class="pbmem" id="pbMem"></div><div id="pbBody"></div>`;
    $("#pbForm").onsubmit = async (e) => {
      e.preventDefault();
      const topic = $("#pbTopic").value.trim() || "general", text = $("#pbText").value.trim();
      const triggers = $("#pbTriggers") ? $("#pbTriggers").value.trim() : "";
      if (!text) return;
      try { await post("/api/lessons", { topic, text, triggers }); $("#pbText").value = ""; if ($("#pbTriggers")) $("#pbTriggers").value = ""; renderPlaybook(); } catch {}
    };
  }
  renderMemoryCleanup();
  const lessons = [...(pb.lessons || [])].sort((a, b) => b.ts - a.ts);
  const groups = {};
  lessons.forEach((l) => (groups[l.topic || "General"] ||= []).push(l));
  const shared = pb.shared || [], keys = (st) => new Set(shared.filter((e) => e.status === st).flatMap((e) => [sharedKey(e.text), sharedKey(e.original)]));
  const isShared = keys("active"), isWaiting = keys("suggested");
  const html = `<div class="playbook">${sharedBlock(shared)}
    <section id="pbFindings"><h3 class="section-h">What your businesses found out</h3>
      ${findings?.length ? findings.slice(0, limit).map(findingCard).join("") : `<p class="muted">${findings ? "No findings shared yet." : "Findings unavailable. Try again later."}</p>`}
      ${findings?.length > limit ? '<button class="btn" data-more-findings>Show more</button>' : ""}
    </section>
    <p class="muted">What the company has learned: lessons recorded by agents and curated by management. New hires get the relevant ones in their briefings.</p>
    ${pb.text ? `<section><h3 class="section-h">Company playbook</h3><div class="box pbtext">${esc(pb.text)}</div></section>` : ""}
    ${Object.keys(groups).length ? Object.entries(groups).map(([topic, ls]) => `<section><h3 class="section-h">${esc(topic)} <span class="muted">· ${ls.length}</span></h3>
      ${ls.map((l) => `<div class="lesson${l.pinned ? " pinned" : ""}"><div class="lt">${l.pinned ? `<span class="lpin" title="Pinned: the memory clean-up never edits or merges it">📌</span> ` : ""}${esc(l.text)}</div><div class="lm">${esc(lessonAuthors(l))} · ${clock(l.ts)} · ${ago(l.ts)} ago${l.sources ? ` · merged from ${l.sources.length}` : ""}</div>
        <div class="ltrig">${(l.triggers || []).length ? `When: ${l.triggers.map((w) => `<span class="chip">${esc(w)}</span>`).join(" ")}` : `<span class="muted">Always considered (no triggers)</span>`}
        <button class="btn small" data-lhist="${esc(l.id)}" title="Every version of this lesson: who changed it, what changed, revert or pin it">History</button> <button class="btn small" data-ledit="${esc(l.id)}" title="Change the text. The old text stays in its history.">Edit</button> <button class="btn small" data-ltrig="${esc(l.id)}">Edit triggers</button> ${isShared.has(sharedKey(l.text)) ? `<span class="badge">shared</span>` : isWaiting.has(sharedKey(l.text)) ? `<span class="badge" title="Approve it at the top of this page">suggested for all</span>` : `<button class="btn small" data-lshare="${esc(l.id)}" title="Give this lesson to all your businesses, new ones too">Share</button>`} <button class="btn small" data-lretire="${esc(l.id)}" title="Out of date? Take it out of the playbook so nobody acts on it">Retire</button></div></div>`).join("")}</section>`).join("")
      : `<div class="empty">No lessons recorded yet. They appear as agents finish work and leaders run retrospectives.</div>`}
  </div>`;
  const body = $("#pbBody");
  if (body.dataset.h !== html) { body.innerHTML = html; body.dataset.h = html; }
  body.onclick = async (e) => {
    if (e.target.closest("[data-more-findings]")) {
      UI.findingsLimit = limit + 6;
      return renderPlaybook();
    }
    const remove = e.target.closest("[data-remove-finding]");
    if (remove) {
      if (!confirm("Remove this finding from the shared list for all businesses?")) return;
      remove.disabled = true;
      try {
        await post("/api/found-tools/remove", { id: remove.dataset.removeFinding }, company);
        await renderPlaybook();
      } catch { remove.disabled = false; }
      return;
    }
    const sh = e.target.closest("[data-shact]");
    if (sh) {
      const act = sh.dataset.shact, url = `/api/shared-lessons/${encodeURIComponent(sh.dataset.shid)}/${act}`;
      const x = shared.find((s) => s.id === sh.dataset.shid); if (!x) return;
      let sent = act === "approve" ? { text: x.text } : {};   // the words you're looking at
      if (act === "edit") {
        const v = prompt("Edit this lesson for all your businesses.", x.text);
        if (v === null || !v.trim() || v.trim() === x.text) return;
        sent = { text: v.trim() };
      } else if (act === "retire" && !confirm("Stop sharing this lesson? Your businesses stop seeing it, except one that learned it itself.")) return;
      try { await post(url, sent); if (act === "approve") toast("Every business reads it from now on.", "report"); } catch {}
      renderPlaybook();
      return;
    }
    const ls = e.target.closest("[data-lshare]");
    if (ls) {
      try { await post(`/api/lessons/${encodeURIComponent(ls.dataset.lshare)}/share`, {}); toast("Every business reads it from now on.", "report"); } catch {}
      renderPlaybook();
      return;
    }
    const r = e.target.closest("[data-lretire]");
    if (r) {
      const why = prompt("Retire this lesson? Agents stop seeing it. Why is it out of date? (optional, shown in the feed)", "");
      if (why === null) return;
      try { await post(`/api/lessons/${encodeURIComponent(r.dataset.lretire)}/retire`, { reason: why }); renderPlaybook(); } catch {}
      return;
    }
    const ed = e.target.closest("[data-ledit]");
    if (ed) {
      const l = (pb.lessons || []).find((x) => x.id === ed.dataset.ledit); if (!l) return;
      const v = prompt("Edit this lesson. The old text stays in its history, so you can compare or revert it later.", l.text);
      if (v === null || !v.trim() || v.trim() === l.text) return;
      try { await post(`/api/lessons/${encodeURIComponent(l.id)}/edit`, { text: v.trim() }); renderPlaybook(); } catch {}
      return;
    }
    const b = e.target.closest("[data-ltrig]"); if (!b) return;
    const l = (pb.lessons || []).find((x) => x.id === b.dataset.ltrig); if (!l) return;
    const v = prompt("Trigger words, separated by commas. The lesson goes into a prompt only when one appears in the task or a leader's events. Leave blank to always consider it.", (l.triggers || []).join(", "));
    if (v === null) return;
    try { await post(`/api/lessons/${encodeURIComponent(l.id)}/triggers`, { triggers: v }); renderPlaybook(); } catch {}
  };
}

const lessonAuthors = (l) => [...new Set((l.sources && l.sources.length ? l.sources : [l]).map((s) => nameOf(s.author_id)))].join(", ");

// Lesson history (lesson_history.py): every version of one lesson with word diffs, revert to any version, and pin.
const LH_ACTION = { create: "Created", edit: "Edited", merge: "Merged", merged_into: "Merged into another", drop: "Dropped",
  retire: "Retired", revert: "Reverted", restore: "Restored by undo", undone: "Split back by undo" };
function lhDrawer() {
  let dr = $("#lhist");
  if (!dr) {
    dr = document.createElement("div");
    dr.id = "lhist"; dr.setAttribute("role", "dialog"); dr.setAttribute("aria-label", "Lesson history");
    document.body.appendChild(dr);
    dr.addEventListener("click", lhClick);
  }
  return dr;
}
function closeLessonHistory() { const dr = $("#lhist"); if (dr) dr.classList.remove("open"); UI.lhist = null; }
const lhDiff = (d) => d.map(([op, t]) => op === "=" ? esc(t) : op === "-" ? `<del>${esc(t)}</del>` : `<ins>${esc(t)}</ins>`).join("");
function lhVersion(x, h, newest) {
  const current = h.live && x.v === newest.v;
  const tchg = [...(x.triggers_added || []).map((w) => "+" + w), ...(x.triggers_removed || []).map((w) => "−" + w)];
  const when = (x.triggers || []).length ? `When: ${x.triggers.map((w) => `<span class="chip">${esc(w)}</span>`).join(" ")}` : "";
  const link = (i) => `<button class="linkbtn" data-lhopen="${esc(i)}">${esc(i)}</button>`;
  return `<div class="lver${current ? " cur" : ""}"><div class="lvh"><b>v${x.v}</b><span class="badge">${esc(LH_ACTION[x.action] || x.action)}</span>
      <span class="muted">${esc(x.by === "human" ? "you" : x.by_name)} · ${clock(x.ts)} · ${ago(x.ts)} ago${x.reverted_to ? ` · back to v${x.reverted_to}` : ""}</span>
      ${current ? `<span class="badge">current</span>` : `<button class="btn small" data-lhrevert="${x.v}" title="${h.live ? "Put this version's text and triggers back, as a new version" : "Put this version back into the playbook"}">Revert to v${x.v}</button>`}</div>
    <div class="ldiff">${x.diff ? lhDiff(x.diff) : esc(x.text)}</div>
    ${x.topic_before ? `<div class="lvm">Topic: ${esc(x.topic_before)} → ${esc(x.topic)}</div>` : ""}
    ${when || tchg.length ? `<div class="lvm">${when}${tchg.length ? `${when ? " · " : ""}triggers ${esc(tchg.join(" "))}` : ""}</div>` : ""}
    ${x.why ? `<div class="lvm">Why: ${esc(x.why)}</div>` : ""}
    ${(x.merged_from || []).length ? `<div class="lvm">Merged from: ${x.merged_from.map(link).join(", ")}</div>` : ""}
    ${x.successor ? `<div class="lvm">Into: ${link(x.successor)}</div>` : ""}</div>`;
}
async function openLessonHistory(id) {
  let h;
  try { h = await api("GET", `/api/lessons/${encodeURIComponent(id)}/history`); } catch { return; }
  UI.lhist = id;
  const dr = lhDrawer();
  const newest = h.versions[h.versions.length - 1];
  const where = h.live ? (h.pinned ? "📌 Pinned: the memory clean-up never edits or merges it." : "In the playbook.")
    : h.successor ? `Merged into <button class="linkbtn" data-lhopen="${esc(h.successor)}">${esc(h.successor)}</button>${h.successor_live ? "" : " (no longer in the playbook)"}. Revert a version to bring it back.`
    : h.status === "retired" ? "Retired. Revert a version to bring it back." : "Not in the playbook. Revert a version to bring it back.";
  const hold = h.held_until ? ` You reverted it ${ago(h.reverted_ts)} ago: the memory clean-up leaves it alone until ${esc(new Date(h.held_until * 1000).toLocaleDateString())}.` : "";
  dr.innerHTML = `<div class="dh"><div class="r"><h2>Lesson history</h2><span class="pill">${esc(h.topic)}</span><button class="x" data-lhclose aria-label="Close">×</button></div>
      <div class="muted">${where}${esc(hold)}</div>
      ${h.successor_text ? `<div class="hint">Now part of: ${esc(h.successor_text)}</div>` : ""}
      ${h.live ? `<div class="actions"><button class="btn small" data-lhpin="${h.pinned ? "0" : "1"}" title="A pinned lesson is never edited or merged by the memory clean-up">${h.pinned ? "📌 Unpin" : "📌 Pin"}</button></div>` : ""}</div>
    <div class="dbody">${h.trimmed ? `<div class="hint">Only the first version and the newest ${h.max_versions - 1} are kept.</div>` : ""}
      ${[...h.versions].reverse().map((x) => lhVersion(x, h, newest)).join("")}</div>`;
  dr.classList.add("open");
}
async function lhClick(e) {
  const t = e.target.closest("[data-lhclose],[data-lhopen],[data-lhpin],[data-lhrevert]");
  if (!t) return;
  e.stopPropagation();
  const id = UI.lhist;
  if (t.dataset.lhclose !== undefined) return closeLessonHistory();
  if (t.dataset.lhopen) return openLessonHistory(t.dataset.lhopen);
  if (!id) return;
  if (t.dataset.lhpin) {
    try { await post(`/api/lessons/${encodeURIComponent(id)}/pin`, { pinned: t.dataset.lhpin === "1" }); } catch { return; }
  } else if (t.dataset.lhrevert) {
    const v = Number(t.dataset.lhrevert);
    if (!confirm(`Revert this lesson to version ${v}?\n\nOnly this lesson changes, and the current text stays in its history. The memory clean-up leaves it alone for 7 days.`)) return;
    try {
      const r = await post(`/api/lessons/${encodeURIComponent(id)}/revert`, { v });
      toast(r.restored ? `Lesson back in the playbook (v${r.v}).` : `Lesson reverted to v${v} (now v${r.v}).`, "report");
    } catch { return; }
  }
  openLessonHistory(id);
  if (UI.view === "playbook") renderPlaybook();
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-lhist]");
  if (!b) return;
  e.preventDefault();
  openLessonHistory(b.dataset.lhist);
});

// Memory clean-up (memory.py): a free local model merges duplicate lessons and shortens long notebooks when the GPU is idle.
async function renderMemoryCleanup() {
  const box = $("#pbMem");
  if (!box) return;
  let m = null;
  try { const r = await fetch("/api/memory", { headers: coHeaders() }); if (r.ok) m = await r.json(); } catch {}
  if (!m) return;
  const last = m.last_run ? `Last clean-up ${ago(m.last_run)} ago${m.last_summary && m.last_summary !== "running" ? ": " + m.last_summary.replace(/^Memory clean-up: /, "") : ""}` : "No clean-up yet.";
  const how = m.ollama ? `Runs on a free local model after ${Math.round(m.idle_needed_s / 60)} quiet minutes on the GPU, at most every ${Math.round(m.every_s / 3600)} hours.`
    : "Needs Ollama running: it never uses Claude.";
  const html = `<span class="section-h">Memory clean-up</span>
    <button class="btn" id="memRun" ${m.running || !m.ollama ? "disabled" : ""} title="Merge duplicate lessons and shorten long leader notebooks now, on a free local model">${m.running ? "Cleaning up…" : "Clean up now"}</button>
    <button class="btn" id="memUndo" ${m.undo && !m.running ? "" : "disabled"} title="${esc(m.undo ? m.undo.summary : "Nothing to undo")}">Undo last clean-up</button>
    <span class="muted">${esc(last)} ${esc(how)}</span>`;
  if (box.dataset.h === html) return;
  box.innerHTML = html; box.dataset.h = html;
  if ($("#memRun")) $("#memRun").onclick = async () => {
    try { await post("/api/memory/consolidate"); toast("Memory clean-up started. The result shows in the feed.", "report"); renderPlaybook(); } catch {}
  };
  if ($("#memUndo")) $("#memUndo").onclick = async () => {
    if (!confirm("Undo the last memory clean-up?\n\n" + ((m.undo || {}).summary || ""))) return;
    try { const r = await post("/api/memory/undo"); toast(r.text || "Undone.", "report"); renderPlaybook(); } catch {}
  };
}
// ---------------------------------------------------------------- Brain tab: facts every agent reads
const BRAIN_CATS = ["brand", "product", "rules", "pricing", "customers", "other"];
const BRAIN_LABEL = { brand: "Brand voice", product: "Product", rules: "Rules", pricing: "Pricing", customers: "Customers", other: "Other" };
function brainFactForm({ title, text = "", category = "other", source = "boss", id = null, submit = "Save" }) {
  form({ title, submit, fields: [
    { type: "info", text: "One short fact (up to 300 characters). Every agent reads it in every prompt." },
    { name: "text", type: "textarea", label: "Fact", value: String(text) },
    { name: "category", type: "select", label: "About", value: category, options: BRAIN_CATS.map((c) => ({ value: c, label: BRAIN_LABEL[c] })) }],
    onSubmit: (v) => {
      if (!v.text) { toast("Type the fact first.", "error"); throw new Error("empty"); }
      return id ? api("PATCH", "/api/brain", { id, text: v.text, category: v.category })
                : post("/api/brain", { text: v.text, category: v.category, source });
    } });
}
function brainCard(c) {
  const sug = c.status === "suggested";
  const gone = (c.replaces || []).map((id) => (S.brain || []).find((x) => x.id === id && x.status === "active" && !x.pinned)).filter(Boolean);
  return `<div class="bfact${sug ? " sug" : ""}${c.pinned ? " pinned" : ""}" data-bf="${esc(c.id)}">
    <div class="bt">${c.pinned ? `<span title="Pinned: always first">📌</span> ` : ""}${esc(c.text)}</div>${gone.length ? `
    <div class="muted">Replaces: ${gone.map((x) => esc(x.text)).join(" · ")}</div>` : ""}
    <div class="bm"><span class="badge">${esc(BRAIN_LABEL[c.category] || c.category)}</span>${c.assumed ? `<span class="badge" title="You haven't said this. Edit it to make it your own fact, or delete it.">Team's assumption</span>` : ""}<span>${esc(c.source || "")}${c.by && c.by !== "human" ? " · " + esc(nameOf(c.by)) : ""} · ${ago(c.ts)} ago</span>
      <span class="bacts">${sug ? `<button class="btn small primary" data-bfact="approve">Approve</button>`
        : `<button class="chip" data-bfact="pin">${c.pinned ? "Unpin" : "Pin"}</button>`}
      <button class="chip" data-bfact="edit">Edit</button><button class="chip" data-bfact="del">${sug ? "Reject" : "Delete"}</button></span></div></div>`;
}
function renderBrain() {
  const el = $("#view-brain");
  if (!el) return;
  if (!$("#brainForm", el)) {
    el.innerHTML = `<div class="brain"><p class="muted">Facts about this business that every agent reads before it works: brand voice, what you sell, prices, customers, house rules. Type them once. Pinned facts come first; agents see up to about 2,500 characters.</p>
      <form class="bform" id="brainForm"><span class="section-h">Add a fact</span>
        <select id="brainCat">${BRAIN_CATS.map((c) => `<option value="${c}">${esc(BRAIN_LABEL[c])}</option>`).join("")}</select>
        <input id="brainText" placeholder="e.g. We sound warm and plain; no jargon.">
        <button class="btn primary">Add</button></form><div id="brainBody"></div><div id="guardBody"></div></div>`;
    UI.guardCo = undefined;
    $("#brainForm").onsubmit = async (e) => {
      e.preventDefault();
      const t = $("#brainText"), cat = $("#brainCat");
      if (!t || !t.value.trim()) return;
      try { await post("/api/brain", { text: t.value.trim(), category: cat ? cat.value : "other" }); t.value = ""; } catch {}
    };
  }
  const facts = [...(S.brain || [])];
  const sug = facts.filter((c) => c.status === "suggested").sort((a, b) => b.ts - a.ts);
  const live = facts.filter((c) => c.status !== "suggested").sort((a, b) => (b.pinned - a.pinned) || (b.ts - a.ts));
  const groups = {};
  live.forEach((c) => (groups[c.category] ||= []).push(c));
  const html = `${sug.length ? `<section><h3 class="section-h">Suggested by your team <span class="muted">· not shared until you approve</span></h3>${sug.map(brainCard).join("")}</section>` : ""}
    ${live.length ? BRAIN_CATS.filter((k) => groups[k]).map((k) => `<section><h3 class="section-h">${esc(BRAIN_LABEL[k])} <span class="muted">· ${groups[k].length}</span></h3>${groups[k].map(brainCard).join("")}</section>`).join("")
      : `<div class="empty">No facts yet. Add the basics: what you sell, who buys it, how you sound, your prices.<br>Or press + Save fact on a feed line or an answer.</div>`}`;
  const body = $("#brainBody");
  if (body && body.dataset.h !== html) { body.innerHTML = html; body.dataset.h = html; }
  if (UI.guardCo !== UI.company) { UI.guardCo = UI.company; renderGuardrails(); }
}

// ---------------------------------------------------------------- Guardrails (in the Brain tab): risky words in
// customer-facing files. Warn = a note to the agent; block = the write is refused. See guardrails.py.
async function renderGuardrails() {
  const el = $("#guardBody");
  if (!el) return;
  const co0 = UI.company;
  let g;
  try { g = await api("GET", "/api/guardrails"); } catch { return; }
  if (UI.company !== co0) return;
  UI.guard = g;
  const sevSel = (r) => `<select data-grsev="${esc(r.name)}" title="Warn: a note to whoever wrote it. Block: the write is refused.">${g.severities.map((v) => `<option value="${v}" ${v === r.severity ? "selected" : ""}>${v}</option>`).join("")}</select>`;
  const what = (r) => [...r.words.slice(0, 10), ...r.patterns.slice(0, 2).map((p) => "/" + p + "/")].join(", ") + (r.words.length > 10 ? `, +${r.words.length - 10} more` : "");
  const row = (r) => `<div class="grule${r.enabled ? "" : " off"}${r.severity === "block" ? " blk" : ""}">
    <div class="grh"><label class="cb"><input type="checkbox" data-gron="${esc(r.name)}" ${r.enabled ? "checked" : ""}> <b>${esc(r.name)}</b></label>
      <span class="badge">${r.builtin ? "built-in" : "yours"}</span>${sevSel(r)}${r.builtin ? "" : `<button class="chip" data-grdel="${esc(r.name)}">Delete</button>`}</div>
    <div class="hint" title="${esc(what(r))}">${esc(what(r))}</div><div class="muted grwhy">Why: ${esc(r.why)}${r.builtin ? "" : ` · files: ${esc(r.globs.join(", "))}`}</div></div>`;
  el.innerHTML = `<section class="guard"><h3 class="section-h">Guardrails <span class="muted">· checked when your team writes customer-facing files (${esc(g.default_globs.join(", "))})</span></h3>
    <p class="muted">Warn: the agent gets a note to rewrite it. Block: the write is refused. Tasks that leave findings in those files are sent back once, and the Gallery marks them ⚠. Code files are never checked.</p>
    <label class="cb"><input type="checkbox" id="grDefaults" ${g.defaults ? "checked" : ""}> Use the built-in rules (trademarks, claims, personal data, placeholders)</label>
    ${g.rules.map(row).join("")}
    <div><button class="btn small" id="grAdd">Add a rule</button></div>
    <h3 class="section-h">Allowed words <span class="muted">· never flagged in this business</span></h3>
    <div class="gallow">${g.allow.map((w) => `<span class="chip">${esc(w)} <button class="x" data-grunallow="${esc(w)}" title="Remove">×</button></span>`).join("") || `<span class="muted">None yet.</span>`}</div>
    ${g.auto_allow.length ? `<div class="hint">Always allowed: ${esc(g.auto_allow.join(", "))} (the business's name, and contact details in its shared facts).</div>` : ""}
    <form class="bform gform" id="grAllowForm"><input id="grAllowWord" maxlength="120" placeholder="e.g. a brand you're licensed to use"><button class="btn">Allow</button></form>
    ${g.pending.length && !questionsHeld() ? `<div class="hint">Waiting for your answer in Questions: ${g.pending.map((p) => esc(p.word)).join(", ")}</div>` : ""}
    <details class="gtry"><summary>Try some text</summary><textarea id="grTry" placeholder="Paste a listing or page text"></textarea><button class="btn small" id="grTryBtn">Check</button><div id="grTryOut"></div></details></section>`;
}
function guardRuleForm() {
  form({ title: "Add a guardrail rule", submit: "Add rule", fields: [
    { type: "info", text: "Words are matched as whole words, any case. Use a regex for anything fancier. Applies to customer-facing files unless you list your own." },
    { name: "name", label: "Name", placeholder: "e.g. Competitor names" },
    { name: "words", type: "textarea", label: "Words or phrases (one per line)", placeholder: "Upscale Pro\nVideoMagic" },
    { name: "pattern", label: "Or a regex (optional)", placeholder: "\\bfree\\s+forever\\b" },
    { name: "severity", type: "select", label: "When found", value: "warn", options: [{ value: "warn", label: "Warn (a note to rewrite it)" }, { value: "block", label: "Block (refuse the write)" }] },
    { name: "why", label: "Why (shown to the agent)", placeholder: "we never name competitors" },
    { name: "globs", type: "textarea", label: "Files (optional, one glob per line)", placeholder: "site/**\nlisting*" }],
    onSubmit: async (v) => {
      const words = v.words.split("\n").map((x) => x.trim()).filter(Boolean), globs = v.globs.split("\n").map((x) => x.trim()).filter(Boolean);
      await post("/api/guardrails/rules", { name: v.name, words, pattern: v.pattern, severity: v.severity, why: v.why, globs });
      toast("Guardrail added", "report"); renderGuardrails();
    } });
}
document.addEventListener("change", (e) => {
  const t = e.target;
  if (t.id === "grDefaults") api("PATCH", "/api/guardrails", { defaults: t.checked }).then(renderGuardrails).catch(renderGuardrails);
  else if (t.dataset && t.dataset.gron !== undefined) api("PATCH", "/api/guardrails/rules", { name: t.dataset.gron, enabled: t.checked }).then(renderGuardrails).catch(renderGuardrails);
  else if (t.dataset && t.dataset.grsev !== undefined) api("PATCH", "/api/guardrails/rules", { name: t.dataset.grsev, severity: t.value }).then(renderGuardrails).catch(renderGuardrails);
});
document.addEventListener("click", async (e) => {
  const t = e.target;
  if (t.id === "grAdd") { e.preventDefault(); guardRuleForm(); return; }
  const del = t.closest && t.closest("[data-grdel]");
  if (del) { if (confirm(`Delete the guardrail "${del.dataset.grdel}"?`)) api("DELETE", "/api/guardrails/rules?name=" + encodeURIComponent(del.dataset.grdel)).then(renderGuardrails).catch(() => {}); return; }
  const un = t.closest && t.closest("[data-grunallow]");
  if (un) { api("DELETE", "/api/guardrails/allow?word=" + encodeURIComponent(un.dataset.grunallow)).then(renderGuardrails).catch(() => {}); return; }
  if (t.id === "grTryBtn") {
    e.preventDefault();
    const out = $("#grTryOut"), text = ($("#grTry") || {}).value || "";
    if (!out || !text.trim()) return;
    try {
      const r = await post("/api/guardrails/check", { text });
      out.innerHTML = r.findings.length ? `<ul>${r.findings.map((f) => `<li class="${f.severity === "block" ? "red" : ""}"><b>${esc(f.match)}</b> · ${esc(f.severity)} · ${esc(f.rule)} <span class="muted">line ${f.line}</span></li>`).join("")}</ul>` : `<div class="hint">Nothing flagged.</div>`;
    } catch {}
  }
});
document.addEventListener("submit", (e) => {
  if (e.target.id !== "grAllowForm") return;
  e.preventDefault();
  const w = $("#grAllowWord");
  if (!w || !w.value.trim()) return;
  post("/api/guardrails/allow", { word: w.value.trim() }).then(() => { toast(`Allowed: ${w.value.trim()}`, "report"); renderGuardrails(); }).catch(() => {});
});
document.addEventListener("click", (e) => {
  const fb = e.target.closest("[data-brainfeed]");
  if (fb) {
    e.preventDefault(); e.stopPropagation();
    const f = S.feed.find((x) => x.id === fb.dataset.brainfeed); if (!f) return;
    const q = answeredQ(f);
    brainFactForm({ title: "Add a shared fact", submit: "Add fact", text: q ? q.answer : String(f.text || "").trim(), source: q ? "your answer" : "feed" });
    return;
  }
  const b = e.target.closest("[data-bfact]"); if (!b) return;
  const card = b.closest("[data-bf]"), c = card && (S.brain || []).find((x) => x.id === card.dataset.bf);
  if (!c) return;
  const kind = b.dataset.bfact;
  if (kind === "approve") api("PATCH", "/api/brain", { id: c.id, approved: true }).then(() => toast("Fact approved: every agent reads it now", "report")).catch(() => {});
  else if (kind === "pin") api("PATCH", "/api/brain", { id: c.id, pinned: !c.pinned }).catch(() => {});
  else if (kind === "edit") brainFactForm({ title: "Edit fact", text: c.text, category: c.category, id: c.id });
  else if (kind === "del" && confirm(c.status === "suggested" ? "Reject this suggested fact?" : "Delete this fact? Agents stop reading it.")) api("DELETE", "/api/brain?id=" + encodeURIComponent(c.id)).catch(() => {});
});

// ---------------------------------------------------------------- Goals tab: what the business is aiming for
const GOAL_STATUS = { open: "Open", met: "Met", dropped: "Dropped" };
const todayIso = () => { const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`; };
const goalOverdue = (g) => g.status === "open" && !!g.due && g.due < todayIso();
const hasTarget = (g) => g.target !== null && g.target !== undefined;
const goalNum = (n) => String(Math.round(Number(n || 0) * 100) / 100);
function goalPct(g) {
  if (hasTarget(g)) return g.target ? Math.max(0, Math.min(100, Math.round(100 * Number(g.current || 0) / g.target))) : 100;
  return g.status === "met" ? 100 : 0;
}
function goalProgressText(g) {
  if (hasTarget(g)) return `${goalNum(g.current)} / ${goalNum(g.target)}${g.metric ? " " + g.metric : ""}`;
  return (g.metric ? g.metric + ": " : "") + (g.status === "met" ? "done" : "not yet");
}
function goalSummary() {
  const live = (S.goals || []).filter((g) => g.status !== "dropped");
  return { met: live.filter((g) => g.status === "met").length, total: live.length, overdue: live.filter(goalOverdue).length };
}
// Header chip: "Goals: 2/5 met". data-mview opens the Goals view (mobile.js switches the tab, on any screen size).
function goalChip() {
  const s = goalSummary();
  if (!s.total) return "";
  return `<button class="stat goalchip" data-mview="goals" title="Business goals${s.overdue ? ` (${s.overdue} overdue)` : ""}: click to open">Goals: <b>${s.met}/${s.total}</b> met${s.overdue ? ` <span class="red">· ${s.overdue} late</span>` : ""}</button>`;
}
function goalOwnerOptions() {
  const rank = (a) => (a.role_tag === "comms" ? 2 : a.kind === "leader" ? 0 : 1);
  const people = Object.values(S.agents).filter(alive).sort((a, b) => rank(a) - rank(b) || a.hired_ts - b.hired_ts);
  return [{ value: "", label: "Nobody: the whole business" }, ...people.map((a) => ({ value: a.id, label: who(a) + (a.kind === "worker" ? " · worker" : "") }))];
}
function goalForm(g = null) {
  const num = (v) => (v === "" ? null : Number(v));
  form({ title: g ? "Edit goal" : "Add a goal", submit: g ? "Save" : "Add goal", fields: [
    { type: "info", text: "A goal leaders can measure, e.g. \"10 sales in January\" or \"Site has an order page\". Leave Target empty for a yes/no goal." },
    { name: "text", label: "Goal", value: g ? g.text : "", placeholder: "e.g. First Etsy listing live" },
    { name: "metric", label: "Measured in (a unit, or what done looks like)", value: g ? g.metric : "", placeholder: "e.g. sales, or order page live" },
    { name: "target", type: "number", label: "Target (a number; empty for yes/no)", value: g && hasTarget(g) ? goalNum(g.target) : "" },
    { name: "current", type: "number", label: "Progress so far", value: g ? goalNum(g.current) : "0" },
    { name: "due", type: "date", label: "Due (optional)", value: g ? g.due || "" : "" },
    { name: "owner_id", type: "select", label: "Owner (their team sees it in briefings)", value: g ? g.owner_id || "" : "", options: goalOwnerOptions() },
    ...(g ? [{ name: "status", type: "select", label: "Status", value: g.status, options: Object.entries(GOAL_STATUS).map(([value, label]) => ({ value, label })) }] : []),
    { name: "notes", type: "textarea", label: "Notes", value: g ? g.notes : "" }],
    onSubmit: (v) => {
      if (!v.text) { toast("Type the goal first.", "error"); throw new Error("empty"); }
      const body = { text: v.text, metric: v.metric, target: num(v.target), current: num(v.current) || 0, due: v.due, owner_id: v.owner_id, notes: v.notes };
      if (!g) return post("/api/goals", body);
      return api("PATCH", "/api/goals", { id: g.id, ...body, status: v.status });
    } });
}
function goalCard(g) {
  const pct = goalPct(g), late = goalOverdue(g), owner = g.owner_id && S.agents[g.owner_id];
  const acts = g.status === "open"
    ? `${hasTarget(g) ? `<button class="chip" data-gact="progress">Update</button>` : ""}<button class="chip" data-gact="met">Mark met</button>`
    : `<button class="chip" data-gact="reopen">Reopen</button>`;
  return `<div class="goal ${esc(g.status)}${late ? " late" : ""}" data-goal="${esc(g.id)}">
    <div class="gt">${esc(g.text)}</div>
    <div class="gbar" role="progressbar" aria-label="Progress" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}"><span style="width:${pct}%"></span></div>
    <div class="gm"><span class="gprog">${esc(goalProgressText(g))}${hasTarget(g) ? ` · ${pct}%` : ""}</span>
      ${g.status !== "open" ? `<span class="badge">${esc(GOAL_STATUS[g.status] || g.status)}</span>` : ""}
      ${g.due ? `<span class="${late ? "red" : ""}">${late ? "overdue: was due" : "due"} ${esc(g.due)}</span>` : ""}
      ${owner ? `<span>owner ${esc(who(owner))}</span>` : ""}
      <span class="bacts">${acts}<button class="chip" data-gact="edit">Edit</button><button class="chip" data-gact="del">Delete</button></span></div>
    ${g.notes ? `<details class="gnotes"><summary>Notes</summary><div>${esc(g.notes)}</div></details>` : ""}</div>`;
}
function renderGoals() {
  const el = $("#view-goals");
  if (!el) return;
  if (!$("#goalsBody", el)) {
    el.innerHTML = `<div class="goals"><p class="muted">A few measurable goals for this business, such as "First Etsy listing live by Jan 15" or "10 sales in January". The CEO and Chief of Staff see every open goal in their briefing, overdue ones flagged; other leaders see the goals their team owns. Leaders report progress, and can propose a goal: you get an A/B question.</p>
      <div><button class="btn primary" id="goalAdd">+ Add goal</button></div><div id="goalsBody"></div></div>`;
    $("#goalAdd").onclick = () => goalForm();
  }
  const gs = [...(S.goals || [])];
  const open = gs.filter((g) => g.status === "open")
    .sort((a, b) => (goalOverdue(b) - goalOverdue(a)) || (a.due || "9999").localeCompare(b.due || "9999") || a.created_ts - b.created_ts);
  const met = gs.filter((g) => g.status === "met").sort((a, b) => b.updated_ts - a.updated_ts);
  const dropped = gs.filter((g) => g.status === "dropped").sort((a, b) => b.updated_ts - a.updated_ts);
  const s = goalSummary();
  const sec = (title, list) => list.length ? `<section><h3 class="section-h">${esc(title)} <span class="muted">· ${list.length}</span></h3>${list.map(goalCard).join("")}</section>` : "";
  const html = gs.length
    ? `<div class="gsum"><b>${s.met}/${s.total}</b> met${s.overdue ? ` · <span class="red">${s.overdue} overdue</span>` : ""}</div>${sec("Open", open)}${sec("Met", met)}${sec("Dropped", dropped)}`
    : `<div class="empty">No goals yet. Add two or three things you can measure, with a date. Leaders then steer the work by them.</div>`;
  const body = $("#goalsBody");
  if (body && body.dataset.h !== html) { body.innerHTML = html; body.dataset.h = html; }
}
function goalAuditDetail(x) {
  const val = (k, v) => (v === null || v === undefined || v === "" ? "none" : k === "owner_id" ? nameOf(v) : String(v));
  const fmt = (o) => Object.entries(o || {}).map(([k, v]) => `${k.replace("_id", "")} ${val(k, v)}`).join(", ");
  const bits = [];
  if (x.before && x.after) bits.push(`${fmt(x.before)} → ${fmt(x.after)}`);
  else if (x.target !== undefined || x.metric) bits.push(hasTarget(x) ? `target ${goalNum(x.target)}${x.metric ? " " + x.metric : ""}` : x.metric || "yes/no");
  if (x.due) bits.push("due " + x.due);
  if (x.note) bits.push("“" + x.note + "”");
  if (x.source) bits.push(x.source);
  if (x.status && !x.before) bits.push("was " + x.status);
  const t = bits.join(" · ");
  return esc(t.length > 220 ? t.slice(0, 220) + "…" : t);
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-gact]"); if (!b) return;
  const card = b.closest("[data-goal]"), g = card && (S.goals || []).find((x) => x.id === card.dataset.goal);
  if (!g) return;
  const kind = b.dataset.gact;
  if (kind === "progress") {
    const v = prompt(`Progress on "${g.text}" (target ${goalNum(g.target)}${g.metric ? " " + g.metric : ""}):`, goalNum(g.current));
    if (v === null || v.trim() === "") return;
    const n = Number(v.trim().replace(/,/g, ""));
    if (!Number.isFinite(n) || n < 0) { toast("Type a number of 0 or more.", "error"); return; }
    post("/api/goals/progress", { id: g.id, current: n }).catch(() => {});
  } else if (kind === "met") post("/api/goals/progress", { id: g.id, status: "met" }).catch(() => {});   // the feed says "Goal met"
  else if (kind === "reopen") post("/api/goals/progress", { id: g.id, status: "open" }).catch(() => {});
  else if (kind === "edit") goalForm(g);
  else if (kind === "del" && confirm(`Delete the goal "${g.text}"? Leaders stop seeing it. To keep it on record, Edit it and set Status to Dropped instead.`))
    api("DELETE", "/api/goals?id=" + encodeURIComponent(g.id)).catch(() => {});
});

// ---------------------------------------------------------------- Inbox tab: every business's questions in one list
// GET /api/decisions lists the open questions to you in every business (decisions.py). Each card answers in place, in
// its own business; "✓ Accept recommended" answers with the option the asker marked (recommended), on a card without a
// form or for a whole business; a form you've changed is sent as it is on screen, and a dialog lists every answer in
// full first. A form card has "Send these answers" instead, and its text box is a note that goes with them, as does
// what's typed on any card when you tap an option or Dismiss (on the first-questions card, codes or "go with your
// picks" typed there are read as an answer: kickoff.note_as_answer). Stale cards (over a day old, asker fired, asked again since) show the reason and any available skip action.
const IBX_KIND = { plan: "plan", goal: "goal proposal", eval: "eval case", exception: "guardrail exception", multi: "several decisions" };
// Header chip: open questions across every business (this one live, the others from the business list).
function inboxCount() {
  const here = openQuestions().length;
  return here + (UI.companies || []).filter((c) => c.id !== UI.company && !c.archived).reduce((n, c) => n + (c.questions || 0), 0);
}
function updateInboxCount() {
  const n = inboxCount();
  for (const badge of document.querySelectorAll("#inboxN, #mobileInboxN")) {
    badge.hidden = !n;
    badge.textContent = n || "";
    badge.parentElement.setAttribute("aria-label", n
      ? `Inbox, ${n} question${n === 1 ? "" : "s"} for you across all businesses`
      : "Inbox");
  }
}
const ibxColor = (c) => (/^#[0-9a-f]{3,8}$/i.test(c || "") ? c : "#4f8cff");
const ibxShort = (s, n = 60) => (String(s).length > n ? String(s).slice(0, n - 1) + "…" : String(s));
const ibxHead = (e) => String(e.text || "").trim().split("\n").find((l) => l.trim()) || "";
// An option that asks you to type something ("B) Change it: <your note>", "B) Edit: type your own reply text").
const ibxNeedsText = (o) => /<your [^>]+>|: type your /i.test(o.label);
// A staff sketch is a short list of shapes, never SVG: only whole numbers in range and these fixed words get into the page.
const IBX_SHAPES = { rect: 4, circle: 3, line: 4, arrow: 4, text: 2, poly: 0 };
const IBX_TONES = ["main", "soft", "accent", "warn", "ground", "sky"];
function ibxSketch(shapes) {
  if (!Array.isArray(shapes) || !shapes.length || shapes.length > 24) return "";
  const parts = [], labels = [], placed = [];
  for (const shape of shapes) {
    if (!Array.isArray(shape)) return "";
    const [kind, ...v] = shape;
    if (!Object.hasOwn(IBX_SHAPES, kind)) return "";
    const last = v[v.length - 1], flat = kind === "line" || kind === "arrow";
    const word = typeof last === "string" ? v.pop() : "";
    if (kind !== "text" && word && !IBX_TONES.includes(word) && !(flat && word === "dash")) return "";
    if (kind === "poly" ? v.length < 6 || v.length > 16 || v.length % 2 : v.length !== IBX_SHAPES[kind]) return "";
    const points = flat || kind === "poly" ? v.length : 2;   // how many of the numbers are x,y places
    if (!v.every((n, i) => Number.isInteger(n) && n >= 0 && n <= (i < points && i % 2 ? 60 : 100))) return "";
    const [x, y, a, b] = v;
    const tone = word ? ` t-${word}` : "";
    // Without a tone, a shape that covers much of the frame is drawn faintly: it is usually the outline of a room or a board.
    const look = (area) => ` class="shape${tone || (area > 2400 ? " big" : "")}"`;
    if (kind === "rect") {
      if (x + a > 100 || y + b > 60) return "";
      parts.push(`<rect${look(a * b)} x="${x}" y="${y}" width="${a}" height="${b}" rx="${Math.min(1.8, a / 4, b / 4)}"/>`);
    } else if (kind === "circle") {
      if (a > Math.min(x, 100 - x, y, 60 - y)) return "";
      parts.push(`<circle${look(3 * a * a)} cx="${x}" cy="${y}" r="${a}"/>`);
    } else if (kind === "poly") {
      const xs = v.filter((_, i) => !(i % 2)), ys = v.filter((_, i) => i % 2);
      const area = Math.abs(xs.reduce((sum, px, i) => sum + px * ys[(i + 1) % ys.length] - xs[(i + 1) % xs.length] * ys[i], 0)) / 2;
      parts.push(`<polygon${look(area)} points="${xs.map((px, i) => `${px},${ys[i]}`).join(" ")}"/>`);
    } else if (kind === "line") {
      parts.push(`<line class="stroke${tone}" x1="${x}" y1="${y}" x2="${a}" y2="${b}"/>`);
    } else if (kind === "arrow") {
      const length = Math.hypot(a - x, b - y);
      if (!length) return "";
      const ux = (a - x) / length, uy = (b - y) / length, head = Math.min(5, length * .6), half = head * .55;
      const bx = a - ux * head, by = b - uy * head, n = (p) => +p.toFixed(2);
      parts.push(`<g class="arrow${tone}"><line class="stroke" x1="${x}" y1="${y}" x2="${n(bx)}" y2="${n(by)}"/><path d="M${a} ${b}L${n(bx - uy * half)} ${n(by + ux * half)}L${n(bx + uy * half)} ${n(by - ux * half)}Z"/></g>`);
    } else {
      if (!word) return "";
      labels.push([x, y, [...word].slice(0, 24)]);
    }
  }
  // Labels go on top of every shape, are pulled inside the frame, and step aside if they would cover an earlier label.
  for (const [x, y, chars] of labels) {
    const wide = chars.reduce((sum, c) => sum + (c.codePointAt(0) > 0x2e7f ? 5.8 : "ijlI.,:;'| ".includes(c) ? 1.8 : /[mwMW@%]/.test(c) ? 5.8 : /[A-Z0-9]/.test(c) ? 4.1 : 3.1), 0);
    const w = Math.min(wide, 101), left = Math.min(Math.max(x, w / 2 - .5), 100.5 - w / 2);
    const spots = [0, 7, -7, 14, -14].map((d) => Math.min(Math.max(y + d, 3), 57));
    const at = spots.find((s) => placed.every(([px, py, pw]) => Math.abs(s - py) >= 6 || Math.abs(left - px) >= (w + pw) / 2)) ?? spots[0];
    placed.push([left, at, w]);
    parts.push(`<text x="${+left.toFixed(2)}" y="${at}"${wide > 80 ? ` textLength="${w}" lengthAdjust="spacingAndGlyphs"` : ""}>${esc(chars.join(""))}</text>`);
  }
  return `<span class="icsketch"><svg viewBox="-3 -3 106 66" role="img" aria-label="Option sketch"><rect class="backdrop" x="-3" y="-3" width="106" height="66" rx="4"/>${parts.join("")}</svg>Sketch</span>`;
}
function ibxCheckin(e) {
  const groups = e.items.length ? e.items : [{ options: e.options }];
  if (!e.checkin_cards?.length || e.ambiguous || groups.length !== e.checkin_cards.length ||
      groups.some((g, i) => !g.options.length || g.options.length !== e.checkin_cards[i].options.length)) return null;
  const used = new Set();
  const cell = (card, big) => `<div class="iccell">${card}${big}</div>`;
  const html = groups.map((it, i) => {
    const shown = [], names = [];      // this question's pictures, to go through them large
    const cards = it.options.map((o, j) => {
      const data = e.checkin_cards[i].options[j];
      const path = String(data.image || "").replaceAll("\\", "/").replace(/^\.\//, "");
      const picture = path && e.images?.includes(path);
      if (picture) { used.add(path); shown.push(path); names.push(`${o.key} · ${data.choice}`); }
      // Beside the card, not in it: looking closer must never choose the option.
      const sketch = picture ? "" : ibxSketch(data.sketch), big = picture || sketch ? `<button type="button" class="btn small icbig" ${picture ? `data-img="${shown.length - 1}"` : "data-sketchbig"} aria-label="Enlarge picture ${esc(o.key)}">⤢ Enlarge</button>` : "";
      const content = `${picture ? `<img loading="lazy" alt="" src="${esc(imgUrl(path, e.business_id))}">` : sketch}
        <span class="icname">${esc(o.key)} · ${esc(data.choice)}</span>
        ${o.recommended ? '<span class="icpick">Staff pick</span>' : ""}
        <span class="iccost">${esc(data.leads_to)}</span>`;
      if (e.picks) return cell(`<div class="icoption done${ibxTag(e, it.n, o.key)[0]}">${content}${ibxTag(e, it.n, o.key)[1]}</div>`, big);
      return cell(e.items.length
        ? `<label class="icoption"><input type="radio" name="ib-${esc(e.business_id)}-${esc(e.id)}-${esc(it.n)}" data-ibitem="${esc(it.n)}" data-draft="q|${esc(e.business_id)}|${esc(e.id)}|${esc(it.n)}" value="${esc(o.key)}">${content}</label>`
        : `<button type="button" class="icoption" data-ibopt="${esc(o.key)}">${content}</button>`, big);
    }).join("");
    return `<fieldset class="icgroup"><legend>${it.n ? esc(it.n) + ". " : ""}${esc(e.checkin_cards[i].title)}</legend>
      <div class="icfound">What we found · ${esc(e.checkin_cards[i].found)}</div>
      <div class="icgrid" data-gal="${esc(JSON.stringify(shown))}" data-galnames="${esc(JSON.stringify(names))}" data-galco="${esc(e.business_id)}">${cards}</div></fieldset>`;
  }).join("");
  return { html: `<div class="icform">${html}</div>`, extras: (e.images || []).filter(x => !used.has(x)) };
}
// An answered question (it has .picks): what was chosen is marked, and nothing on it can be pressed.
const ibxTag = (e, n, key) => (e.picks[n ?? ""] === key ? [" picked", `<span class="yourpick">Your choice</span>`] : ["", ""]);
function ibxDone(e) {
  if (!e.items.length) return !e.options.length ? "" : `<div class="ibradios">${e.options.map((o) => ibxDoneOpt(e, "", o)).join("")}</div>`;
  return `<div class="ibform">${e.items.map((it) => `<div class="ibrow"><span class="ibn">${esc(it.n)}</span><span class="ibt">${esc(it.title)}${it.found ? `<small class="ibfound">${esc(it.found)}</small>` : ""}</span>${it.options.length
    ? `<span class="ibradios">${it.options.map((o) => ibxDoneOpt(e, it.n, o)).join("")}</span>` : `<span class="ibt">${esc(e.fills[it.n] || "Not answered")}</span>`}</div>`).join("")}</div>`;
}
const ibxDoneOpt = (e, n, o) => { const [cls, tag] = ibxTag(e, n, o.key); return `<span class="ibr done${cls}"><b>${esc(o.key)}</b> ${esc(o.label)}${tag}</span>`; };
function ibxForm(e) {
  const rows = e.items.map((it) => it.options.length
    ? `<div class="ibrow"><span class="ibn">${esc(it.n)}</span><span class="ibt">${esc(it.title)}${it.found ? `<small class="ibfound">${esc(it.found)}</small>` : ""}</span><span class="ibradios">${it.options.map((o) =>
        `<label class="ibr${o.recommended ? " rec" : ""}"><input type="radio" name="ib-${esc(e.id)}-${esc(it.n)}" data-ibitem="${esc(it.n)}" data-draft="q|${esc(e.business_id)}|${esc(e.id)}|${esc(it.n)}" value="${esc(o.key)}"${o.recommended ? " checked" : ""}> <b>${esc(o.key)}</b> ${esc(o.label)}</label>`).join("")}</span></div>`
    : `<div class="ibrow"><span class="ibn">${esc(it.n)}</span><span class="ibt">${esc(it.title)}</span><input type="text" data-ibfill="${esc(it.n)}" data-draft="q|${esc(e.business_id)}|${esc(e.id)}|${esc(it.n)}" placeholder="Type it in" maxlength="2000"></div>`).join("");
  return `<div class="ibform">${rows}</div>`;
}
const IBX_LONG = 1500;   // a question written by the rules (prompts.TO_THE_BOSS) fits: only longer ones are folded
const ibxLong = (e, rest) => rest.length > IBX_LONG && e.kind !== "plan";   // a plan is what they're approving: always in full
function planHeading(text) {
  return text.replace(/\s+\(dr_[\w-]+\):?\s*$/, "");
}
function ibxText(e, plan) {
  const head = plan ? planHeading(ibxHead(e)) : ibxHead(e);
  let rest = String(e.text || "").trim().split("\n").slice(1).join("\n").trim();
  // Keep steps, risks, cost and any roadmap. Omit only the repeated button labels.
  if (plan && e.options.length === 3) rest = rest.replace(/\n?A\) Go\r?\nB\) Change it: <your note>\r?\nC\) Stop$/, "");
  return { head, rest };
}
// A card about a changed roadmap alone. On a plan's card the changes come after the plan.
const ibxRoadmap = (e) => /^The roadmap changed: /.test(e.text || "") && (e.roadmap_changes || []).length > 0;
// The question itself, the same while it's open and under Answered.
function ibxAsked(e, { head, rest }, checkin, revision) {
  return `<div class="qfirst">${mdInline(head.replace(/^#+\s*/, ""), e.business_id)}</div>
    ${revisionLabel(revision)}
    ${ibxRoadmap(e) ? `${roadmapChanges(e, e.business_id)}<details class="ibmore"><summary>The whole roadmap in short</summary><div class="qbody md">${md(roadmapRest(rest), e.business_id)}</div></details>` : !rest ? "" : !ibxLong(e, rest) && !e.items.length && !checkin ? `<div class="qbody md">${md(rest, e.business_id)}</div>` : `<details class="ibmore"><summary>${e.items.length ? "The question as they wrote it" : "Full question"}</summary><div class="qbody md">${md(rest, e.business_id)}</div></details>`}
    ${ibxRoadmap(e) ? "" : roadmapChanges(e, e.business_id)}
    ${gallery(checkin ? checkin.extras : e.images, null, true, e.business_id)}`;
}
function nextAnswer(e) {
  const last = e.thread?.at(-1);
  if (last?.by === "human" && !last.note) return "Waiting for an explanation";
  if (e.items.length) return "Choose answers, then send them together.";
  if (e.kind === "plan") return "Approve to start, request changes to revise, or stop the request.";
  if (e.roadmap_for) return ibxRoadmap(e) ? "Approve the changes, ask for revisions or keep the old version." : "Approve to start, request changes or stop this work.";
  return e.options.length ? "Choose an option to answer. Ask keeps the question open." : "Answer to close this question or ask to keep it open.";
}
function ibxCard(e) {
  const plan = e.kind === "plan";
  const revision = plan && e.plan_version ? { version: e.plan_version, note: e.plan_note } : plan && e.business_id === UI.company
    ? Object.values(S.directives).find((d) => d.plan?.qid === e.id)?.plan : null;
  const { head, rest } = ibxText(e, plan);
  const kind = IBX_KIND[e.kind];
  const checkin = ibxCheckin(e);
  // The original text can be folded on long questions and check-ins.
  const folded = ibxRoadmap(e) || ibxLong(e, rest) || e.items.length || checkin;
  const priority = folded && rest.split("\n").filter(line =>
    /[$£€¥]|\b(?:costs?|budget|spend|price|USD|GBP|EUR|blocked|blocker|failed|failure|risk)\b/i.test(line)).join("\n");
  const opts = checkin || e.items.length ? "" : e.options.map((o) => {
    const action = plan && ({ A: "Approve plan", B: "Request changes", C: "Stop request" })[o.key];
    const label = action || e.roadmap_for && roadmapLabel(e, o.key) || `${o.key} \u00b7 ${ibxShort(o.label, 160)}`;
    const primary = plan ? o.key === "A" : o.recommended;
    return `<button class="btn ${primary ? "primary" : ""}" data-ibopt="${esc(o.key)}" title="${esc(label)}">${esc(label)}</button>`;
  }).join("");
  return `<div class="q ibq${e.stale ? (e.stale_reasons.every((reason) => /^waiting /i.test(reason)) ? " waiting" : " stale") : ""}" data-ibq="${esc(e.id)}" data-ibco="${esc(e.business_id)}">
    <div class="qh"><b class="who">${esc(e.from_name)}</b><span class="muted">${esc(e.from)}</span><span class="muted"><span data-ago="${esc(e.ts)}">${ago(e.ts)}</span> ago</span>${kind ? `<span class="badge">${esc(kind)}</span>` : ""}</div>
    ${e.stale ? `<div class="ibstale">${esc(e.stale_reasons.map((s) => s.charAt(0).toUpperCase() + s.slice(1)).join(" · "))}</div>` : ""}
    <div class="simpleOnly nextAnswer">${nextAnswer(e)}</div>
    ${ibxAsked(e, { head, rest }, checkin, revision)}
    ${priority ? `<div class="simpleOnly priorityLines">${esc(priority)}</div>` : ""}
    ${opts ? `<div class="qr ibopts">${opts}</div>` : ""}
    ${e.ambiguous ? `<div class="hint">${BY_NUMBER}</div>` : ""}
    ${checkin ? checkin.html : e.items.length ? ibxForm(e) : ""}
    ${e.items.some((it) => it.options.length) ? `<div class="hint">Changed your mind? Tap your choice again to clear it, or <button type="button" class="linkbtn" data-ibclear>clear them all</button>.</div>` : ""}
    ${threadHtml(e, e.business_id)}
    <div class="row"><textarea rows="1" placeholder="${e.items.length ? "Answer in your own words, or add to your picks…" : "Your own answer, or a question back…"}" data-ibtext data-draft="q|${esc(e.business_id)}|${esc(e.id)}|own"></textarea>${e.items.length ? `<button class="btn primary" data-ibsubmit title="Sends what you picked, what you typed, or both.">Send these answers</button>` : `<button class="btn primary" data-ibfree>${plan ? "Send response" : "Answer"}</button>`}<button class="btn" data-ibask title="Send what you typed as a question instead. This one stays open.">${e.items.length ? "Ask instead" : "Ask"}</button></div>
    <button type="button" class="simpleOnly linkbtn" data-extra aria-expanded="false">Show details</button>
    <button class="btn" data-ibexplain title="Ask them to explain this in plain words. The question stays open.">Explain this</button>
    <div class="simpleOnly cardMeta">Asked by ${esc(e.from)} · ${esc(when(e.ts))}</div>
    <div class="ibacts">${e.items.length || plan ? "" : ibxCan(e) ? `<button class="btn primary" data-ibaccept>✓ Accept recommended</button>` : `<span class="muted">${esc(e.skip_reason)}</span>`}
      ${!e.stale ? "" : `<div class="ibskip">${e.can_dismiss ? `<button class="btn" data-ibdismiss>Skip this question</button>` : ""}<span>${esc(e.dismiss_effect)}</span></div>`}
      <button class="linkbtn" data-ibopen>Open in ${esc(e.business.name)}</button></div>
    ${!e.stale && e.can_dismiss ? `<div class="ibskip ibskipNew"><button type="button" class="linkbtn" data-ibdismiss>Skip this question</button><span>${esc(e.dismiss_effect)}</span></div>` : ""}</div>`;
}
function inboxHtml(d, returned) {
  if (!returned && !d.count && !d.businesses.some((b) => b.held)) return `<div class="empty">You're caught up. No open questions across your businesses.</div>`;
  return d.businesses.filter((b) => b.count || b.held || b.id === returned)
    .map((b) => {
    const rows = d.questions.filter((e) => e.business_id === b.id);
    return `<section class="ibgroup" data-ibbiz="${esc(b.id)}"><div class="ibhead"><span class="codot" style="background:${esc(ibxColor(b.color))}"></span>
      <h3 class="section-h">${esc(b.name)}${b.held ? "" : ` <span class="muted">· ${esc(b.count)}</span>`}</h3>
      ${b.ready ? `<button class="btn primary" data-ibbulk="${esc(b.id)}">✓ Accept recommended (${esc(b.ready)})</button>` : ""}</div>
      ${b.waiting_on_you ? '<div class="ibWaiting">Nobody is working here. Awaiting your reply.</div>' : ""}
      ${b.held ? `<div class="empty">${heldLine(b.held)}</div>` : !rows.length ? `<div class="empty">No open questions for this business.</div>` : ""}${rows.map(ibxCard).join("")}</section>`;
  }).join("");
}
function historyCard(q) {
  const date = (ts) => new Date(ts * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
  const status = q.status === "answered" ? "Answered" : q.status === "expired" ? "Expired" : "Withdrawn";
  const text = (title, value) => value ? `<div><strong>${title}</strong><p>${esc(value)}</p></div>` : "";
  const checkin = ibxCheckin(q);
  return `<article class="decisionRecord">
    <div class="ibhead"><span class="badge">${status}</span><strong>${esc(q.business.name)}</strong>
      <span>${esc(q.kind)}</span><span>${q.closed_ts ? date(q.closed_ts) : "Asked " + date(q.ts)}</span></div>
    <div class="muted">Asked by ${esc(q.from_name)}${q.closed_ts ? " on " + date(q.ts) : ""}</div>
    ${ibxAsked(q, ibxText(q, q.kind === "Plan"), checkin)}
    ${q.ambiguous ? "" : checkin ? checkin.html : ibxDone(q)}
    ${threadHtml(q, q.business_id)}
    ${text("Your answer", q.answer_left)}${text("Your note", q.note)}${text("Their reply", q.reply)}${text("Reason", q.reason)}
    ${q.context ? `<details><summary>What this was about</summary><p>${esc(q.context)}</p></details>` : ""}
  </article>`;
}

function setupInboxHistory() {
  const pane = $("#ibxHistory"), list = $("#ibxHistoryList"), more = $("#ibxMore");
  const search = $("#ibxHistorySearch"), scope = $("#ibxHistoryScope"), status = $("#ibxHistoryStatus");
  let version = 0, timer;
  async function load(append = false) {
    clearTimeout(timer);
    if (pane.hidden) return;
    const request = ++version;
    const biz = scope.value === "current" ? UI.company : "";
    if (!append) list.replaceChildren();
    const params = new URLSearchParams({ offset: list.childElementCount, search: search.value.trim(), business: biz || "" });
    status.textContent = "Loading history\u2026";
    more.hidden = true;
    try {
      const page = await api("GET", "/api/decisions/history?" + params);
      if (request !== version) return;
      list.insertAdjacentHTML("beforeend", page.questions.map(historyCard).join(""));
      more.hidden = list.childElementCount >= page.count;
      status.textContent = page.count ? `Showing ${list.childElementCount} of ${page.count}, newest first`
        : search.value.trim() ? "No matches. Try different words or all businesses." : "No answered or withdrawn questions here yet.";
    } catch {
      if (request === version) status.textContent = "Could not load history. Select Refresh to try again.";
    }
  }
  function show(history) {
    ++version;
    ++UI.ibxN;
    clearTimeout(timer);
    pane.hidden = !history;
    $("#ibxBody").hidden = history;
    if (history) delete $("#ibxBody").dataset.returnTo;
    $("#inboxStatus").hidden = true;
    $("#ibxHelp").hidden = history;
    $("#ibxOpen").setAttribute("aria-pressed", String(!history));
    $("#ibxAnswered").setAttribute("aria-pressed", String(history));
    $("#inboxTitle").textContent = history ? "Decision history" : "Inbox";
    if (history) load(); else renderInbox();
  }
  $("#ibxOpen").onclick = () => show(false);
  $("#ibxAnswered").onclick = () => show(true);
  $("#ibxRefresh").onclick = scope.onchange = () => load();
  more.onclick = () => load(true);
  search.oninput = () => {
    ++version;
    clearTimeout(timer);
    more.hidden = true;
    timer = setTimeout(() => load(), 250);
  };
}

// Let the newest refresh consume a local success once, even if polling wins the race.
function afterInboxSave(business) {
  const body = $("#ibxBody");
  if (UI.view !== "inbox" || !body || !$("#ibxHistory")?.hidden) return;
  body.dataset.returnTo = business;
  return renderInbox();
}

async function renderInbox() {
  const el = $("#view-inbox");
  if (!el) return;
  if (window.welcomeInbox && await window.welcomeInbox(el)) return;
  if (!$("#ibxBody", el)) {
    el.innerHTML = `<div class="ibx">
      <div class="inboxTitle"><h2 id="inboxTitle">Questions for you</h2>
        <details id="ibxHelp"><summary>How answers work</summary>
          <p>Questions from all your businesses appear here. Choosing an answer sends it immediately unless the card has a separate Send button. Use Ask to get more information first.</p>
          <p>Accept recommended uses the suggested answers. Questions without suggestions stay open.</p>
        </details>
      </div>
      <div class="historySwitch" role="group" aria-label="Inbox view">
        <button class="btn" id="ibxOpen" aria-pressed="true">Open</button>
        <button class="btn" id="ibxAnswered" aria-pressed="false">Answered</button>
      </div>
      <section id="ibxHistory" hidden>
        <div class="historyFilters">
          <input id="ibxHistorySearch" type="search" placeholder="Search questions, answers and notes" aria-label="Search decision history">
          <select id="ibxHistoryScope" aria-label="Businesses in history"><option value="all">All businesses</option><option value="current">This business</option></select>
          <button class="btn" id="ibxRefresh">Refresh</button>
        </div>
        <p id="ibxHistoryStatus" class="muted" role="status"></p>
        <div id="ibxHistoryList"></div>
        <button class="btn" id="ibxMore" hidden>Show older decisions</button>
      </section>
      <div id="inboxStatus" role="status" hidden></div>
      <div id="ibxBody"><div class="empty">Loading questions...</div></div></div>`;
    setupInboxHistory();
  }
  if (!$("#ibxHistory").hidden) { $("#ibxRefresh").click(); return; }
  const n = (UI.ibxN = (UI.ibxN || 0) + 1);
  let d;
  try {
    d = await api("GET", "/api/decisions");
  } catch {
    if (n !== UI.ibxN) return;
    delete $("#ibxBody").dataset.returnTo;
    const status = $("#inboxStatus");
    const loaded = !!$("#ibxBody").dataset.h;
    if (!loaded) $("#ibxBody").replaceChildren();
    status.textContent = loaded ? "Showing the last available questions. Retrying..." : "Could not load your questions. Retrying...";
    status.hidden = false;
    return;
  }
  if (n !== UI.ibxN) return;   // a newer request is on its way
  $("#inboxStatus").hidden = true;
  $("#inboxTitle").textContent = d.count ? `${d.count} question${d.count === 1 ? "" : "s"} for you` : "Inbox";
  UI.ibx = d;
  const body = $("#ibxBody"), key = JSON.stringify({ ...d, revisions: Object.values(S.directives).map((x) => x.plan?.qid).filter(Boolean), questions: d.questions.map((e) => ({ ...e, age_s: 0 })) });
  const returned = UI.inboxTarget || body.dataset.returnTo;
  delete UI.inboxTarget;
  delete body.dataset.returnTo;
  if (body.dataset.h !== key || returned || body.dataset.deferred) {
    // A group moving up can require negative scrollTop. Keep the reading order
    // during editing, then apply the newest-first order on the next idle refresh.
    const editing = !returned && [...body.querySelectorAll("[data-ibq]")].some(row =>
      (row.contains(document.activeElement) || row.querySelector("[data-ibtext]")?.value) && visibleInList(row, body));
    if (editing && body.dataset.h === key) return;
    Drafts.pass();
    const kept = ibxKeep(body), back = holdPlace(body, "[data-ibq]", "ibq");
    const order = new Map([...body.querySelectorAll("[data-ibbiz]")].map((g,i) => [g.dataset.ibbiz,i]));
    const businesses = editing ? [...d.businesses].sort((a,b) =>
      (order.get(a.id) ?? Infinity) - (order.get(b.id) ?? Infinity)) : d.businesses;
    body.innerHTML = inboxHtml({ ...d, businesses }, returned);
    body.dataset.h = key;
    body.dataset.deferred = businesses.some((b,i) => b !== d.businesses[i]) ? "1" : "";
    kept();
    back();
  }
  if (!returned || UI.view !== "inbox" || body.hidden || document.activeElement.matches("input, textarea, select, [contenteditable]")) return;
  const group = [...body.querySelectorAll("[data-ibbiz]")].find(g => g.dataset.ibbiz === returned);
  const target = group?.querySelector("h3") || body.querySelector(".empty");
  if (!target) return;
  target.tabIndex = -1;
  target.focus({ preventScroll: true });
  (group || target).scrollIntoView({ block: "start", behavior: "instant" });
}
// Remember what you typed, picked or opened on each card; returns a function that puts it back after a redraw.
function ibxKeep(body) {
  const fields = (card) => [...card.querySelectorAll("input, textarea, details, [data-extra]")];
  const was = new Map([...body.querySelectorAll("[data-ibq]")].map((c) => [c.dataset.ibco + "/" + c.dataset.ibq,
    fields(c).map((f) => ({ expanded: f.getAttribute("aria-expanded"), v: f.value, on: f.checked, open: f.open, focus: f === document.activeElement, at: f.type === "radio" ? null : f.selectionStart }))]));
  return () => body.querySelectorAll("[data-ibq]").forEach((c) => {
    const old = was.get(c.dataset.ibco + "/" + c.dataset.ibq);
    if (old) fields(c).forEach((f, i) => {
      const o = old[i]; if (!o) return;
      if (f.hasAttribute("data-extra")) {
        if (o.expanded === "true") { f.setAttribute("aria-expanded", "true"); f.textContent = "Hide details"; }
        return;
      }
      if (f.tagName === "DETAILS") { f.open = o.open; return; }
      if (f.type === "radio") f.checked = o.on; else f.value = o.v;
      if (f.tagName === "TEXTAREA" && o.v) autogrow(f, 200);
      if (o.focus) { f.focus({ preventScroll: true }); if (o.at != null) f.setSelectionRange(o.at, o.at); }
    });
  });
}
// Tapping (or Space on) the choice that's already picked clears it: a radio button can't do that by itself.
let ibxWas = null;
document.addEventListener("pointerdown", (ev) => {
  const r = ev.target.closest("#view-inbox label")?.querySelector("input[data-ibitem]");
  ibxWas = r?.checked ? r : null;
});
document.addEventListener("click", (ev) => {
  if (!ev.target.matches("input[data-ibitem]")) return;
  if (ev.target === ibxWas) ev.target.checked = false;
  ibxWas = null;
});
document.addEventListener("click", (ev) => {
  if (!ev.target.matches("[data-ibclear]")) return;
  ev.target.closest("[data-ibq]").querySelectorAll("input[data-ibitem]").forEach((r) => { r.checked = false; });
});
document.addEventListener("keydown", (ev) => {
  if (ev.key !== " " || ev.repeat || !ev.target.matches("input[data-ibitem]:checked")) return;
  const r = ev.target;
  r.checked = false;
  ev.preventDefault();
  r.addEventListener("keyup", (up) => up.preventDefault(), { once: true });   // letting go would pick it again
});
const ibxEntry = (card) => ((UI.ibx || {}).questions || []).find((e) => e.id === card.dataset.ibq && e.business_id === card.dataset.ibco);
const ibxCardEl = (e) => [...document.querySelectorAll("#view-inbox [data-ibq]")].find((c) => c.dataset.ibq === e.id && c.dataset.ibco === e.business_id);
// The asker marked an answer for everything that has options (typed items are asked for).
const ibxCan = (e) => !!e.recommended_answer || (e.recommended.length > 0 && e.missing.length > 0 && e.missing.every((m) => m.type === "text"));
// What a card would send, read from the screen: your picks and typed text, not the original recommendation.
// {rows, picks, fill, need: [typed items still empty]}, or {why} when it can't be sent.
function ibxPlan(e) {
  const card = ibxCardEl(e);
  if (!card) return { why: "it's no longer on screen" };
  if (!ibxCan(e)) return { why: e.skip_reason };
  const p = { rows: [], picks: {}, fill: {}, need: [] };
  const note = card.querySelector("[data-ibtext]").value.trim();
  if (note && !e.items.length) return { why: "you typed your own answer: press Answer to send it, or clear it" };
  if (note) p.note = note;
  if (!e.items.length) {
    const o = e.options.find((x) => x.send === e.recommended_answer);
    if (!o) return { why: e.skip_reason || "no option is marked recommended" };
    p.rows.push({ key: o.key, label: o.label });
    return p;
  }
  for (const it of e.items) {
    const at = (a) => `[${a}="${CSS.escape(String(it.n))}"]`;
    if (it.options.length) {
      const r = card.querySelector(at("data-ibitem") + ":checked"), o = r && it.options.find((x) => x.key === r.value);
      if (!o) return { why: `item ${it.n} has nothing picked` };
      p.picks[it.n] = o.key;
      p.rows.push({ n: it.n, title: it.title, key: o.key, label: o.label, changed: !e.recommended.includes(it.n + o.key) });
    } else {
      const v = card.querySelector(at("data-ibfill")).value.trim();
      if (v) p.fill[it.n] = v; else p.need.push(it.n);
      p.rows.push({ n: it.n, title: it.title, text: v });
    }
  }
  return p;
}
function ibxDialog(title, body, submit, onOk) {
  const m = $("#modal");
  m.innerHTML = `<form class="mbox wide ibdlg"><h3>${esc(title)}</h3><div class="iblist" tabindex="0">${body}</div>
    <div class="foot"><button type="button" class="btn" data-close>Cancel</button>${submit ? `<button class="btn primary">${esc(submit)}</button>` : ""}</div></form>`;
  m.classList.add("open");
  const fm = $("form", m), first = fm.querySelector(".iblist input") || fm.querySelector(".foot .btn:last-child");
  first.focus({ preventScroll: true });
  fm.onsubmit = (ev) => { ev.preventDefault(); if (submit && onOk(fm) !== false) closeModal(); };
}
const ibxRow = (qid, r) => `<li>${r.n != null ? `<b>${esc(r.n)}${esc(r.key || "")}</b> <span class="ibt">${esc(r.title)}</span>` : ""}
  ${r.key ? `<div>${r.n == null ? `<b>${esc(r.key)}</b> ` : ""}${esc(r.label)}${r.changed ? ` <span class="badge">your choice</span>` : ""}</div>`
    : r.text ? `<div>${esc(r.text)}</div>` : `<input type="text" data-dlgfill="${esc(r.n)}" data-dlgq="${esc(qid)}" maxlength="2000" placeholder="Type it in" aria-label="${esc(r.title)}">`}</li>`;
function ibxResult(r, sent, left) {
  const n = r.answered?.length || 0;
  const skipped = (r.skipped || []).map(s => ({
    e: sent.find(x => x.e.id === s.id && x.e.business_id === s.business_id)?.e,
    why: s.reason
  })).concat(left);
  const body = $("#ibxBody");
  $("#batchResult")?.remove();
  if (!skipped.length || !body) return toast(`Answered ${n}.`, "report");
  const label = `${sent[0].e.business.name} · Answered ${n} · Skipped ${skipped.length}`;
  const box = document.createElement("section");
  box.id = "batchResult";
  box.innerHTML = `<button class="linkbtn">Dismiss</button>
    <details><summary>${esc(label)} · Review skipped</summary>
      <ol>${skipped.map(({ e, why }) => `<li>${e ? `<button class="linkbtn">${esc(ibxHead(e))}</button>` : "Question unavailable"}
      <div>${esc(why)}</div></li>`).join("")}</ol>
    </details>`;
  $("button", box).onclick = () => box.remove();
  box.querySelectorAll("li").forEach((row, i) => {
    const link = $("button", row);
    if (!link) return;
    link.onclick = () => {
      const card = ibxCardEl(skipped[i].e);
      if (!card) return toast("That question is no longer in the open list.", "report");
      card.tabIndex = -1;
      card.focus({ preventScroll: true });
      flash(card);
    };
  });
  body.before(box);
  toast(label + ". Review skipped questions at the top of Inbox.", "alert");
}
// Show every answer in full, then send exactly those. `left`: cards that aren't included, and why.
function ibxAccept(list, left = []) {
  const body = list.map(({ e, plan }) => `<section><div><b>${esc(e.business.name)}, ${esc(e.from_name)}:</b> ${esc(ibxHead(e))}</div>
    <ul>${plan.rows.map((r) => ibxRow(e.id, r)).join("")}${plan.note ? `<li><b>Your note:</b> ${esc(plan.note)}</li>` : ""}</ul></section>`).join("")
    + (left.length ? `<section><h4>Not included (${left.length})</h4><ul>${left.map(({ e, why }) => `<li>${esc(ibxHead(e))}<div class="muted">${esc(why)}</div></li>`).join("")}</ul></section>` : "");
  const n = list.length;
  ibxDialog(!n ? "Nothing to accept" : n === 1 ? "Send this answer?" : `Send these ${n} answers?`, body, !n ? "" : n === 1 ? "Send" : `Send all ${n}`, (fm) => {
    const take = (k) => Object.fromEntries(list.map(({ e, plan }) => [e.id, { ...plan[k] }]));
    const fill = take("fill"), picks = take("picks");
    for (const i of fm.querySelectorAll("[data-dlgfill]")) {
      if (!i.value.trim()) { toast(`Type item ${i.dataset.dlgfill} first.`, "error"); i.focus(); return false; }
      fill[i.dataset.dlgq][i.dataset.dlgfill] = i.value.trim();
    }
    const notes = Object.fromEntries(list.filter(({ plan }) => plan.note).map(({ e, plan }) => [e.id, plan.note]));
    const send = (xs) => { if (xs.length) post("/api/decisions/accept_recommended", { business: xs[0].e.business_id, ids: xs.map(({ e }) => e.id), picks, fill, notes })
      .then((r) => { for (const { e } of xs) if ((r.answered || []).some((a) => a.id === e.id)) { const c = ibxCardEl(e), b = c && c.querySelector("[data-ibtext]"); if (b) b.value = ""; } return r; })
      .then(r => {
        ibxResult(r, xs, left);
        return r.answered?.length ? afterInboxSave(xs[0].e.business_id) : renderInbox();
      }).catch(() => renderInbox()); };
    const odd = list.map(({ e }) => ({ e, items: ibxOdd(e, fill[e.id]) })).filter((x) => x.items.length);
    if (!odd.length) { send(list); return; }
    for (const { e } of list) for (const [n, v] of Object.entries(fill[e.id])) {   // the next dialog replaces this one: keep what you typed
      const card = ibxCardEl(e), box = card && card.querySelector(`[data-ibfill="${CSS.escape(n)}"]`);
      if (box) box.value = v;
    }
    askOrAnswer(odd.map((x) => ibxOddText(x.items)).join("\n"), () => {
      odd.forEach((x) => ibxAsk(x.e, ibxOddText(x.items), x.items.map((i) => i.text)));
      send(list.filter(({ e }) => !odd.some((x) => x.e === e)));
    }, () => send(list), true);
    return false;   // the question took this dialog's place
  });
}
// Typed items that read like questions, and how they're asked: "Legal name: which one?"
const ibxOdd = (e, fill) => e.items.map((it) => ({ title: it.title, text: fill[it.n] || "" })).filter((x) => looksAsked(x.text));
const ibxOddText = (items) => items.map((x) => `${x.title}: ${x.text}`).join("\n");
// typed: what to clear from the card's boxes once it's sent.
const ibxKept = {};   // question id -> the text a prompt left in its answer box (a newer one replaces it)
function ibxAsk(e, text, typed = [text]) {
  return askBack(e.id, e.business_id, questionText(text), () => {
    const card = ibxCardEl(e);
    if (card) card.querySelectorAll("[data-ibtext],[data-ibfill]").forEach((i) => { if (i.value.trim() && typed.includes(i.value.trim())) i.value = ""; });
    renderInbox();
  });
}
// Ask before a stop choice closes a directive. Leave free-form interpretation to the server.
const changePlaceholder = (value) => /^\s*B[):]\s*Change it:\s*$/i.test(value);
function emptyChange(value) {
  if (!changePlaceholder(value)) return false;
  toast("Describe what you want changed first.", "error");
  return true;
}
function planFeedback(answer) {
  const value = answer.trim();
  const words = (value.toLowerCase().match(/[a-z]+(?:['\u2019][a-z]+)?/g) || []).join(" ");
  if (/^(?:option\s+)?\(?c\s*(?:[).:,\u2013\u2014-]|$)/i.test(value) ||
      /^(?:(?:no|nope|please|just|ok|okay|nah)\W+)*(?:stop|cancel|abort|drop|halt|kill)(?:\W+(?:it|this|that|please|now|all|the|plan|directive|thanks|everything|for|whole|thing|work|project))*\W*$/i.test(words)) {
    return confirm("Stop this request? Any unfinished tasks tied to it will be canceled.") ? "Stop request sent." : null;
  }
  if (/^a$/i.test(value)) return "Plan approval sent.";
  if (/^b[):]/i.test(value)) return "Changes requested.";
  return "Plan response sent.";
}

// The same decision can be open in the Inbox and in a question panel.
const pendingAnswers = new Set();
// Only the server knows whether a reply actually approved the work.
function showAnswerReceipt(result, business, id, name) {
  const bar = $("#answerReceipt"), dialog = $("#answerRecord"), content = $("#answerContent");
  const message = result?.receipt || "Answer sent.";
  $("span", bar).textContent = name ? name + " · " + message : message;
  bar.hidden = false;
  $("#dismissReceipt").onclick = () => { bar.hidden = true; };
  $("#viewAnswer").onclick = async () => {
    const request = new AbortController();
    dialog.onclose = () => { request.abort(); content.replaceChildren(); };
    content.textContent = "Loading your answer…";
    dialog.showModal();
    try {
      const params = new URLSearchParams({ business, qid: id });
      const page = await api("GET", "/api/decisions/history?" + params, undefined, business);
      if (request.signal.aborted) return;
      const row = page.questions.find(q => q.id === id && q.business_id === business);
      if (row) content.innerHTML = historyCard(row);
      else content.textContent = "This answer is no longer available in history.";
    } catch {
      if (!request.signal.aborted) content.textContent = "Could not load your answer. Close and try again.";
    }
  };
}

async function submitAnswer(business, id, send, receipt = "Answer sent.") {
  const key = JSON.stringify([business, id]);
  if (pendingAnswers.has(key)) return;
  pendingAnswers.add(key);
  const cards = [...document.querySelectorAll("[data-ibq], [data-qid]")].filter((card) =>
    (card.dataset.ibco ?? UI.company) === business && (card.dataset.ibq ?? card.dataset.qid) === id);
  const inPanel = !$("#qpanel").hidden && cards.some(c => c.closest("#qpList"));
  const buttons = cards.flatMap((card) => [...card.querySelectorAll("button:enabled")]);
  cards.forEach((card) => card.setAttribute("aria-busy", "true"));
  buttons.forEach((button) => button.disabled = true);
  let sent = false;
  try {
    await send();
    sent = true;
    if (inPanel) {
      const active = document.activeElement;
      const editingOther = active.matches("input, textarea, select, [contenteditable]") &&
        active.closest("[data-qid]")?.dataset.qid !== id;
      if (!$("#qpanel").hidden && UI.company === business && !editingOther) {
        $("#qpList").scrollTop = 0;
        $("#qpTitle").tabIndex = -1;
        $("#qpTitle").focus({ preventScroll: true });
      }
      if (UI.view === "inbox") await renderInbox();
    } else await afterInboxSave(business);
  } catch { /* api() displays the error and the draft remains available. */ }
  finally {
    pendingAnswers.delete(key);
    cards.forEach((card) => card.removeAttribute("aria-busy"));
    if (!sent) buttons.forEach((button) => button.disabled = false);
    else cards.filter((card) => card.isConnected).forEach((card) => {
      card.inert = true;
      card.insertAdjacentHTML("afterbegin", `<div role="status">${receipt} Waiting for refresh.</div>`);
    });
  }
}

function confirmPlanChoice(answer, note) {
  if (!/^A(?:[):.]|$)/i.test(answer) || !note) return true;
  return confirm("Approve this plan as written? Your note will accompany approval. To request changes instead, cancel and send your response.");
}
async function answerQuestion(id, answer, note = "") {
  if (changePlaceholder(note)) note = "";
  if ((S.questions[id]?.plan_for || S.questions[id]?.roadmap_for) && !confirmPlanChoice(answer, note)) return;
  const feedback = S.questions[id]?.plan_for ? planFeedback(answer) : "";
  if (feedback === null) return;
  const company = UI.company;
  return submitAnswer(company, id, async () => {
    if (note) {
      // Older servers silently ignore an extra note. Keep the draft instead.
      const spec = await api("GET", "/openapi.json");
      const path = Object.keys(spec.paths || {}).find((key) => /^\/api\/questions\/[^/]+\/answer$/.test(key));
      const ref = spec.paths[path]?.post?.requestBody?.content?.["application/json"]?.schema?.$ref;
      if (!spec.components?.schemas?.[ref?.split("/").pop()]?.properties?.note) {
        toast("Your note is still here. Open Inbox to send it with your choice on this server.", "error");
        throw new Error("Notes unavailable");
      }
    }
    const name = UI.companyMeta?.name;
    const result = await post(`/api/questions/${id}/answer`, { answer, note }, company);
    if (company === UI.company) showAnswerReceipt(result, company, id, name);
  });
}

async function ibxAnswer(e, answer, note = "") {
  if (changePlaceholder(note)) note = "";
  if (e.kind === "plan" && !confirmPlanChoice(answer, note)) return;
  const feedback = e.kind === "plan" ? planFeedback(answer) : "";
  if (feedback === null) return;
  return submitAnswer(e.business_id, e.id, async () => {
    const result = await post("/api/decisions/answer", { id: e.id, business: e.business_id, answer, note });
    const box = note && ibxCardEl(e)?.querySelector("[data-ibtext]");
    if (box) box.value = "";
    showAnswerReceipt(result, e.business_id, e.id, e.business.name);
  });
}
document.addEventListener("click", (ev) => {
  const t = ev.target.closest("[data-ibask],[data-ibexplain],[data-ibopt],[data-ibfree],[data-ibsubmit],[data-ibaccept],[data-ibbulk],[data-ibdismiss],[data-ibopen]");
  if (!t || !t.closest("#view-inbox")) return;
  if (t.dataset.ibbulk) {
    const all = ((UI.ibx || {}).questions || []).filter((e) => e.business_id === t.dataset.ibbulk).map((e) => {
      const plan = e.bulk_skip ? { why: e.bulk_skip } : ibxPlan(e);
      return { e, plan, why: plan.why || (plan.need.length ? `item ${plan.need.join(", ")} needs typing in` : "") };
    });
    ibxAccept(all.filter((x) => !x.why), all.filter((x) => x.why)); return;
  }
  const card = t.closest("[data-ibq]"), e = card && ibxEntry(card);
  if (!e) return;
  if (t.dataset.ibopt) {
    const o = e.options.find((x) => x.key === t.dataset.ibopt);
    if (!o) return;
    if (e.kind === "plan" && o.key === "B") {
      const box = card.querySelector("[data-ibtext]");
      if (!/^B[):]/i.test(box.value)) box.value = "B) Change it: " + box.value;
      box.focus();
      box.setSelectionRange(box.value.length, box.value.length);
      return;
    }
    const typed = card.querySelector("[data-ibtext]").value.trim(), note = typed === ibxKept[e.id] ? "" : typed;   // what you'd typed goes with the answer
    if (ibxNeedsText(o)) {
      const v = prompt(`${o.key}) ${o.label}`);
      if (v === null || !v.trim()) return;
      const full = `${o.key}: ${v.trim()}`, box = card.querySelector("[data-ibtext]");
      if (!box.value.trim() || box.value === ibxKept[e.id]) box.value = ibxKept[e.id] = full;   // kept on the card if it isn't sent after all
      // A reply to a customer may well hold a "?"; a note to the team that reads like a question is checked.
      if (/: type your /i.test(o.label)) ibxAnswer(e, full, note); else askOrAnswer(v.trim(), () => ibxAsk(e, v.trim(), [full]), () => ibxAnswer(e, full, note));
      return;
    }
    ibxAnswer(e, o.send, note); return;
  }
  const box = card.querySelector("[data-ibtext]"), own = box.value.trim();
  if (t.dataset.ibexplain !== undefined) { ibxAsk(e, ""); return; }
  if (t.dataset.ibask !== undefined) {
    if (e.kind === "plan" && emptyChange(own)) return;
    if (!own) { toast("Type your question first, or tap Explain this.", "error"); box.focus(); return; }
    if (looksAsked(own)) { ibxAsk(e, own); return; }
    askOrAnswer(own, () => ibxAsk(e, own), () => {
      if (e.items.length) ibxCardEl(e)?.querySelector("[data-ibsubmit]")?.click();
      else if (e.kind !== "plan" || !emptyChange(own)) ibxAnswer(e, own);
    }, true);
    return;
  }
  if (t.dataset.ibfree !== undefined && e.kind === "plan" && emptyChange(own)) return;
  if (t.dataset.ibfree !== undefined) { if (own) askOrAnswer(own, () => ibxAsk(e, own), () => ibxAnswer(e, own)); else toast("Type an answer first.", "error"); return; }
  if (t.dataset.ibsubmit !== undefined) {
    const picks = [], typed = [], blank = [], fill = {};
    for (const it of e.items) {
      if (it.options.length) {
        const r = card.querySelector(`[data-ibitem="${CSS.escape(String(it.n))}"]:checked`);
        if (r) picks.push(`${it.n}${r.value}`); else blank.push(it.n);
      } else {
        const i = card.querySelector(`[data-ibfill="${CSS.escape(String(it.n))}"]`), v = i ? i.value.trim() : "";
        if (v) { typed.push(`${it.n}: ${v}`); fill[it.n] = v; } else blank.push(it.n);
      }
    }
    if (!picks.length && !typed.length) {       // only their own words: that's an answer too
      if (own) askOrAnswer(own, () => ibxAsk(e, own), () => ibxAnswer(e, own));
      else toast("Pick an answer, or type one in your own words.", "error");
      return;
    }
    const odd = ibxOdd(e, fill);
    const go = () => askOrAnswer(ibxOddText(odd), () => ibxAsk(e, ibxOddText(odd), odd.map((x) => x.text)), () => {
      if (blank.length && !confirm(`Item ${blank.join(", ")} has no answer yet. Send the rest without it? The question closes.`)) return;
      ibxAnswer(e, [picks.join(" "), ...typed].filter(Boolean).join("\n"), own);
    }, odd.length > 0);
    askOrAnswer(own, () => ibxAsk(e, own), go);   // a note that reads like a question is checked first
    return;
  }
  if (t.dataset.ibaccept !== undefined) { const plan = ibxPlan(e); if (plan.why) toast(`Not sent: ${plan.why}.`, "error"); else ibxAccept([{ e, plan }]); return; }
  if (t.dataset.ibdismiss !== undefined) {
    if (!e.can_dismiss) return;
    skipQuestion(e.business_id, e.business.name, e.from_name, e, ibxHead(e));
    return;
  }
  if (t.dataset.ibopen !== undefined) { switchCompany(e.business_id); openQPanel(); }
});
setInterval(() => { if (UI.view === "inbox" && !document.hidden && $("#ibxHistory")?.hidden) renderInbox(); }, 5000);

// ---------------------------------------------------------------- Evals tab: saved test cases, re-run to compare
// A set is a few test cases for one role. Run it on a tier; each run is compared with the one before it, so a change
// (a tier moved to a local model, an edited lesson) shows up as a pass-rate change and a list of newly failing cases.
const EVAL_GRADERS = { contains: "Contains all of these", not_contains: "Contains none of these", regex: "Matches a regex",
  max_words: "At most N words", json_keys: "Is JSON with these keys", judge: "Judged by a model (a rubric)" };
const EVAL_STATUS = { pass: "pass", fail: "FAIL", skipped: "skipped", error: "error" };
const pctTxt = (x) => (x === null || x === undefined ? "n/a" : Math.round(100 * x) + "%");
function evalChange(ch) {
  if (ch === null || ch === undefined) return "";
  const pts = Math.round(100 * ch);
  return `<span class="${pts < 0 ? "red" : pts > 0 ? "up" : "muted"}">${pts > 0 ? "+" : ""}${pts} pts</span>`;
}
function graderValue(g) {
  if (!g) return "";
  if (g.type === "contains" || g.type === "not_contains") return (g.values || []).join("\n");
  if (g.type === "json_keys") return (g.keys || []).join("\n");
  if (g.type === "regex") return g.pattern || "";
  if (g.type === "max_words") return String(g.max ?? "");
  return g.rubric || "";
}
function graderText(g) {
  if (!g) return "";
  if (g.type === "max_words") return `at most ${g.max} words`;
  return `${(EVAL_GRADERS[g.type] || g.type).toLowerCase()}: ${graderValue(g).split("\n").join(", ")}`;
}
function evalRunning(run) {
  if (!run) return "";
  return `<div class="evbusy">Running <b>${esc(run.name)}</b> on ${esc(displayModel(run.tier))}: case ${Math.min(run.done + 1, run.total)} of ${run.total}${run.case ? ` · ${esc(run.case)}` : ""}${run.activity ? ` · ${esc(run.activity)}` : ""}</div>`;
}
function evalSetCard(s) {
  const l = s.last;
  const last = l ? `<span class="gprog">last run ${esc(pctTxt(l.pass_rate))} (${l.passed}/${l.passed + l.failed}) on ${esc(displayModel(l.tier))}, ${esc(ago(l.ts))} ago</span> ${evalChange(s.change)}`
    : `<span>never run</span>`;
  return `<div class="evset" data-evset="${esc(s.id)}">
    <div class="gt">${esc(s.name)}</div>
    <div class="gm"><span>as ${esc(s.role)}</span>${s.target ? `<span>on ${esc(s.target)}</span>` : ""}<span>${s.cases} case${s.cases === 1 ? "" : "s"}</span>
      ${last}${s.newly_failing ? ` <span class="red">${s.newly_failing} newly failing</span>` : ""}
      <span class="bacts"><button class="chip" data-eact="open">Open</button></span></div></div>`;
}
async function renderEvals() {
  const el = $("#view-evals");
  if (!el) return;
  if (UI.evalSet) return renderEvalSet(el, UI.evalSet);
  let d;
  try { d = await api("GET", "/api/evals"); } catch { return; }
  if (UI.view !== "evals" || UI.evalSet) return;
  UI.evalTiers = d.tiers || [];
  const sets = d.sets || [];
  el.innerHTML = `<div class="evals"><p class="muted">Saved test cases for a role, re-run on demand. Before you trust a change (a tier moved from Claude to a local model, an edited playbook lesson, a new GPU driver), run the set and compare: each run shows its pass rate against the run before, and the cases that newly fail. Runs are one model call per case, with no tools: no tasks are made and nobody is disturbed.</p>
    <div><button class="btn primary" data-eact="newset">+ New eval set</button></div>${evalRunning(d.running)}
    ${sets.length ? sets.map(evalSetCard).join("") : `<div class="empty">No eval sets yet. Make one for a role you care about (say, Copywriter), add three or four typical tasks with a check each, and run it on the tier that role uses.</div>`}</div>`;
}
function evalCaseCard(c, last) {
  const r = last && (last.results || []).find((x) => x.case_id === c.id);
  return `<div class="evcase" data-evcase="${esc(c.id)}">
    <div class="gt">${r ? `<span class="evst ${esc(r.status)}">${esc(EVAL_STATUS[r.status] || r.status)}</span> ` : ""}${esc(c.input.title)}</div>
    ${c.input.instructions ? `<details class="gnotes"><summary>Instructions</summary><div>${esc(c.input.instructions)}</div></details>` : ""}
    <div class="gm"><span>check: ${esc(graderText(c.grader))}</span>${c.suggested ? `<span class="amber">suggested from the task's result: check it</span>` : ""}${c.source ? `<span>from ${esc(c.source)}</span>` : ""}
      <span class="bacts"><button class="chip" data-eact="editcase">Edit</button><button class="chip" data-eact="delcase">Delete</button></span></div></div>`;
}
function evalFlips(cmp) {
  if (!cmp) return "";
  const li = (x) => `<li><b>${esc(x.title)}</b>${x.reason ? ` · ${esc(x.reason)}` : ""}</li>`;
  return `${cmp.newly_failing.length ? `<div class="evreg red"><b>Newly failing (regressions)</b><ul>${cmp.newly_failing.map(li).join("")}</ul></div>` : ""}
    ${cmp.newly_passing.length ? `<div class="evfix up"><b>Newly passing</b><ul>${cmp.newly_passing.map(li).join("")}</ul></div>` : ""}`;
}
function evalRun(r, open, i = 0, total = 1) {
  const graded = r.passed + r.failed, cmp = r.vs_prev;
  const extra = [r.skipped ? `${r.skipped} skipped` : "", r.errors ? `${r.errors} errors` : "", r.status !== "done" ? r.status : ""].filter(Boolean).join(", ");
  const rows = (r.results || []).map((x) => `<div class="evres ${esc(x.status)}"><div><span class="evst ${esc(x.status)}">${esc(EVAL_STATUS[x.status] || x.status)}</span> <b>${esc(x.title)}</b> <span class="muted">${esc(x.reason || "")} · ${esc(String(x.duration_s))} s · ${fmtTok(x.tokens)} tok</span></div>
    ${x.output ? `<pre>${esc(x.output)}</pre>` : ""}</div>`).join("");
  return `<details class="evrun"${open ? " open" : ""}><summary><b>${esc(pctTxt(r.pass_rate))}</b> (${r.passed}/${graded}) ${evalChange(cmp && cmp.change)}
    <span class="muted">· ${esc(new Date(r.ts * 1000).toLocaleString())} · ${esc(displayModel(r.tier))}${r.model ? ` (${esc(r.model)})` : ""} · ${esc(String(r.duration_s))} s · ${fmtTok(r.tokens)} tok${extra ? ` · ${esc(extra)}` : ""}${cmp ? ` · vs ${esc(cmp.prev_tier)}` : ""}</span>
    ${cmp && cmp.newly_failing.length ? `<span class="red">· ${cmp.newly_failing.length} newly failing</span>` : ""}</summary>
    ${r.note && r.status !== "done" ? `<div class="amber">${esc(r.note)}</div>` : ""}
    ${r.status === "done" && !cmp && i < total - 1 ? `<div class="muted">No earlier finished run with the same cases to compare with.</div>` : ""}
    ${evalFlips(cmp)}${rows}</details>`;
}
async function renderEvalSet(el, id) {
  let d;
  try { d = await api("GET", "/api/evals/" + encodeURIComponent(id)); } catch { UI.evalSet = null; return; }
  if (UI.view !== "evals" || UI.evalSet !== id) return;
  UI.evalDetail = d;
  const s = d.set, runs = d.runs || [], last = runs[0], busy = d.running;
  const tiers = UI.evalTiers || [];
  const pick = UI.evalTier || (tiers.includes(s.target) ? s.target : "");
  const opts = [`<option value="">Default${s.target ? " (" + esc(s.target) + ")" : ""}</option>`,
    ...tiers.map((t) => `<option value="${esc(t)}" ${t === pick ? "selected" : ""}>${esc(t)}${S.config.tiers[t] ? " · " + esc(S.config.tiers[t].label || "") : ""}</option>`)].join("");
  const cmp = d.comparison;
  el.innerHTML = `<div class="evals">
    <div><button class="chip" data-eact="back">← All eval sets</button></div>
    <div class="evhead"><div class="gt">${esc(s.name)}</div>
      <div class="gm"><span>answers as ${esc(s.role)}</span>${s.target ? `<span>target ${esc(s.target)}</span>` : ""}<span>${s.cases.length} case${s.cases.length === 1 ? "" : "s"}</span>
        <span class="bacts"><button class="chip" data-eact="editset">Edit</button><button class="chip" data-eact="delset">Delete</button></span></div></div>
    <div class="evrunbar"><label>Run on <select id="evTier">${opts}</select></label>
      <button class="btn primary" data-eact="run" ${busy || !s.cases.length ? "disabled" : ""}>Run</button>
      ${busy && busy.set_id === s.id ? `<button class="btn danger" data-eact="cancel">Cancel run</button>` : ""}
      <span class="hint">Claude tiers count against your budgets. Judge checks use the junior tier, and are skipped when Claude has no room.</span></div>
    ${evalRunning(busy)}
    ${last ? `<div class="evlast">Last run: <b>${esc(pctTxt(last.pass_rate))}</b> on ${esc(displayModel(last.tier))}${cmp ? ` · was ${esc(pctTxt(cmp.prev_pass_rate))} on ${esc(cmp.prev_tier)} ${evalChange(cmp.change)}` : ""}</div>${evalFlips(cmp)}` : ""}
    <section><h3 class="section-h">Cases <span class="muted">· ${s.cases.length}</span></h3>
      <div><button class="btn" data-eact="addcase">+ Add case</button> <button class="btn" data-eact="fromtask">+ From a finished task</button></div>
      ${s.cases.length ? s.cases.map((c) => evalCaseCard(c, last)).join("") : `<div class="empty">No cases yet. Add a typical task and a check for its answer.</div>`}</section>
    <section><h3 class="section-h">Run history <span class="muted">· ${runs.length}</span></h3>
      ${runs.length ? runs.map((r, i) => evalRun(r, i === 0, i, runs.length)).join("") : `<div class="empty">Not run yet.</div>`}</section></div>`;
  const sel = $("#evTier", el); if (sel) sel.onchange = () => { UI.evalTier = sel.value; };
}
function evalSetForm(s = null) {
  form({ title: s ? "Edit eval set" : "New eval set", submit: s ? "Save" : "Create", fields: [
    { name: "name", label: "Name", value: s ? s.name : "", placeholder: "e.g. copywriter-basics" },
    { name: "role", label: "Answers as (a job title)", value: s ? s.role : "", placeholder: "e.g. Copywriter" },
    { type: "info", text: "Target: a tier (" + (UI.evalTiers || []).join(", ") + ") or a staff member's title, whose tier, specialty and coaching notes are used. You can pick another tier for each run." },
    { name: "target", label: "Target", value: s ? s.target : "", placeholder: "e.g. local, or Copywriter" }],
    onSubmit: async (v) => {
      if (!v.name) { toast("Name the set first.", "error"); throw new Error("empty"); }
      if (s) { await api("PATCH", "/api/evals/" + encodeURIComponent(s.id), v); }
      else { const r = await post("/api/evals", v); UI.evalSet = r.id; UI.evalTier = ""; }
      renderEvals();
    } });
}
function evalCaseForm(c = null) {
  const s = UI.evalDetail && UI.evalDetail.set; if (!s) return;
  form({ title: c ? "Edit case" : "Add a case", submit: c ? "Save" : "Add case", fields: [
    { name: "title", label: "Task title", value: c ? c.input.title : "", placeholder: "e.g. Holiday sale announcement" },
    { name: "instructions", type: "textarea", label: "Instructions (the brief)", value: c ? c.input.instructions : "" },
    { name: "type", type: "select", label: "Check", value: c ? c.grader.type : "contains", options: Object.entries(EVAL_GRADERS).map(([value, label]) => ({ value, label })) },
    { type: "info", text: "Value: words or phrases one per line (contains / contains none), a regex (case-insensitive), a word limit, JSON keys one per line, or the judge's rubric." },
    { name: "value", type: "textarea", label: "Value", value: c ? graderValue(c.grader) : "" }],
    onSubmit: async (v) => {
      if (!v.title) { toast("Give the case a title.", "error"); throw new Error("empty"); }
      const body = { title: v.title, instructions: v.instructions, grader: { type: v.type, value: v.value } };
      const base = "/api/evals/" + encodeURIComponent(s.id) + "/cases";
      if (c) await api("PATCH", base + "/" + encodeURIComponent(c.id), body); else await post(base, body);
      renderEvals();
    } });
}
function evalFromTask() {
  const s = UI.evalDetail && UI.evalDetail.set; if (!s) return;
  const done = Object.values(S.tasks).filter((t) => t.status === "done" || t.status === "failed")
    .sort((a, b) => (b.created_ts || 0) - (a.created_ts || 0)).slice(0, 100);
  if (!done.length) { toast("No finished tasks yet.", "error"); return; }
  form({ title: "Case from a finished task", submit: "Add case", fields: [
    { type: "info", text: "The task's title and instructions become the case. A check is guessed from its result: edit it after." },
    { name: "task", type: "select", label: "Task", value: done[0].id, options: done.map((t) => ({ value: t.id, label: `${t.title.slice(0, 80)} (${t.status})` })) }],
    onSubmit: async (v) => {
      await post(`/api/evals/${encodeURIComponent(s.id)}/cases/from_task/${encodeURIComponent(v.task)}`);
      renderEvals();
    } });
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-eact]"); if (!b) return;
  const kind = b.dataset.eact, d = UI.evalDetail, s = d && d.set;
  const card = b.closest("[data-evset]"), ccard = b.closest("[data-evcase]");
  const c = ccard && s && s.cases.find((x) => x.id === ccard.dataset.evcase);
  if (kind === "newset") evalSetForm();
  else if (kind === "open" && card) { UI.evalSet = card.dataset.evset; UI.evalTier = ""; renderEvals(); }
  else if (kind === "back") { UI.evalSet = null; UI.evalDetail = null; renderEvals(); }
  else if (kind === "editset" && s) evalSetForm(s);
  else if (kind === "delset" && s && confirm(`Delete the eval set "${s.name}", its ${s.cases.length} cases and its run history?${d.running && d.running.set_id === s.id ? " Its run in progress is cancelled." : ""}`))
    api("DELETE", "/api/evals/" + encodeURIComponent(s.id)).then(() => { UI.evalSet = null; renderEvals(); }).catch(() => {});
  else if (kind === "addcase") evalCaseForm();
  else if (kind === "editcase" && c) evalCaseForm(c);
  else if (kind === "delcase" && c && confirm(`Delete the case "${c.input.title}"?`))
    api("DELETE", `/api/evals/${encodeURIComponent(s.id)}/cases/${encodeURIComponent(c.id)}`).then(() => renderEvals()).catch(() => {});
  else if (kind === "fromtask") evalFromTask();
  else if (kind === "cancel" && s) post(`/api/evals/${encodeURIComponent(s.id)}/cancel`).then(() => renderEvals()).catch(() => {});
  else if (kind === "run" && s) {
    const sel = $("#evTier"), tier = sel ? sel.value : "";
    b.disabled = true;
    post(`/api/evals/${encodeURIComponent(s.id)}/run`, { tier: tier || null }).then(() => renderEvals()).catch(() => { b.disabled = false; });
  }
});

// ---------------------------------------------------------------- Tables tab: business records (orders, leads, manifests)
// One grid per table: click a cell to edit it, a header to sort, the filter box to narrow. Agents read and write the
// same rows with table_query / table_add_row; private columns are masked for workers (never for you).
const TBL_TYPES = { text: "Text", number: "Number", date: "Date (YYYY-MM-DD)", bool: "Yes / no", choice: "Choice (a list of options)", link: "Link (a workspace file)" };
const tblUrl = (slug, rest = "") => "/api/tables/" + encodeURIComponent(slug) + rest;
function tblText(c, v) {
  if (v === null || v === undefined || v === "") return "";
  if (c.type === "bool") return v ? "yes" : "no";
  return String(v);
}
function tblCell(c, v) {
  const t = tblText(c, v);
  if (!t) return `<span class="muted">—</span>`;
  if (c.type === "bool") return v ? "✓" : `<span class="muted">no</span>`;
  if (c.type === "link") return `<a href="#" data-openpath="${esc(t)}">${esc(t)}</a>`;
  return esc(t.length > 200 ? t.slice(0, 200) + "…" : t);
}
function tblColHead(c) {
  const bits = [c.type === "choice" ? "choice" : c.type, c.private ? "private" : ""].filter(Boolean).join(", ");
  return `${esc(c.name)} <span class="muted">${esc(bits)}</span>`;
}
async function renderTables() {
  const el = $("#view-tables");
  if (!el) return;
  if (UI.tbl) return renderTable(el, UI.tbl);
  let d;
  try { d = await api("GET", "/api/tables"); } catch { return; }
  if (UI.view !== "tables" || UI.tbl) return;
  const list = d.tables || [];
  el.innerHTML = `<div class="tables"><p class="muted">Records the business keeps: orders, leads, a page manifest. Staff can find, add and edit records. Team leads can also create tables. A <b>private</b> column (a customer's email) is hidden from workers and never shows in the feed, the audit log or search. Up to ${d.caps.tables} tables of ${d.caps.rows.toLocaleString()} rows each.</p>
    <div class="tbar"><button class="btn primary" data-tact="new">+ New table</button><button class="btn" data-tact="import">Import CSV</button></div>
    ${d.in_prompts ? `<div class="hint">Leaders' briefings say: ${esc(d.in_prompts)}</div>` : ""}
    ${list.length ? list.map((t) => `<div class="tcardx" data-tslug="${esc(t.slug)}">
      <div class="gt">${esc(t.name)}</div>${t.description ? `<div class="muted">${esc(t.description)}</div>` : ""}
      <div class="gm"><span>${t.rows.toLocaleString()} row${t.rows === 1 ? "" : "s"}</span><span>${t.columns.map((c) => esc(c.name) + (c.private ? " (private)" : "")).join(", ")}</span>
        <span>changed ${esc(ago(t.updated_ts))} ago${t.by && t.by !== "human" ? ` · made by ${esc(nameOf(t.by))}` : ""}</span>
        <span class="bacts"><button class="chip" data-tact="open">Open</button></span></div></div>`).join("")
      : `<div class="empty">No tables yet. Make one for records the team keeps (say, orders: customer, price, status, due date), or import a CSV. Leaders can also make one when they need it.</div>`}</div>`;
}
function tblRows(d) {
  const f = (UI.tblFilter || "").trim().toLowerCase();
  let rows = d.row_list.slice();
  if (f) rows = rows.filter((r) => d.columns.some((c) => tblText(c, r.values[c.name]).toLowerCase().includes(f)) || r.id.includes(f));
  const s = UI.tblSort;
  if (s && s.col) {
    const c = d.columns.find((x) => x.name === s.col);
    if (c) {
      const key = (r) => { const v = r.values[c.name]; return c.type === "number" || c.type === "bool" ? Number(v) : String(v).toLowerCase(); };
      const have = rows.filter((r) => r.values[c.name] !== undefined && r.values[c.name] !== null && r.values[c.name] !== "");
      const empty = rows.filter((r) => !have.includes(r));
      have.sort((a, b) => { const x = key(a), y = key(b); return (x < y ? -1 : x > y ? 1 : 0) * s.dir; });
      rows = have.concat(empty);
    }
  }
  return rows;
}
function tblBody(d) {
  const rows = tblRows(d);
  const n = `<div class="hint">${rows.length === d.row_list.length ? `${rows.length.toLocaleString()} rows` : `${rows.length.toLocaleString()} of ${d.row_list.length.toLocaleString()} rows match`}. Click a cell to edit it.</div>`;
  if (!d.columns.length) return `<div class="empty">This table has no columns. Add one with + Column.</div>`;
  if (!rows.length) return n + `<div class="empty">${d.row_list.length ? "No rows match the filter." : "No rows yet. Add one, or import a CSV."}</div>`;
  const shown = rows.slice(0, 1000);
  const more = rows.length > shown.length ? `<div class="hint">Showing the first 1,000. Narrow with the filter, or export the CSV for the rest.</div>` : "";
  if (isPhone()) {
    return n + shown.map((r) => `<div class="trowcard" data-trow="${esc(r.id)}">${d.columns.map((c) => `<div class="tkv"><span class="muted">${esc(c.name)}${c.private ? " (private)" : ""}</span><span class="tcell" data-tcell="${esc(c.name)}">${tblCell(c, r.values[c.name])}</span></div>`).join("")}
      <div class="tkv"><span class="muted">${esc(r.id)}</span><button class="chip" data-tact="delrow">Delete</button></div></div>`).join("") + more;
  }
  const s = UI.tblSort || {};
  return n + `<div class="tgridwrap"><table class="tgrid"><thead><tr>${d.columns.map((c) => `<th><span class="tsort" data-tsort="${esc(c.name)}" title="Sort">${tblColHead(c)}${s.col === c.name ? (s.dir > 0 ? " ▲" : " ▼") : ""}</span>
      <button class="tcolbtn" data-tcol="${esc(c.name)}" title="Edit or delete this column" aria-label="Edit column ${esc(c.name)}">⋯</button></th>`).join("")}<th></th></tr></thead>
    <tbody>${shown.map((r) => `<tr data-trow="${esc(r.id)}">${d.columns.map((c) => `<td class="tcell ${esc(c.type)}" data-tcell="${esc(c.name)}">${tblCell(c, r.values[c.name])}</td>`).join("")}
      <td class="tdel"><button class="chip" data-tact="delrow" title="Delete this row (${esc(r.id)})">×</button></td></tr>`).join("")}</tbody></table></div>` + more;
}
async function renderTable(el, slug) {
  let d;
  try { d = await api("GET", tblUrl(slug)); } catch { UI.tbl = null; return; }
  if (UI.view !== "tables" || UI.tbl !== slug) return;
  UI.tblData = d;
  const sortSel = isPhone() ? `<select id="tblSortSel"><option value="">Sort: as added</option>${d.columns.flatMap((c) => [1, -1].map((dir) => `<option value="${dir}:${esc(c.name)}" ${UI.tblSort && UI.tblSort.col === c.name && UI.tblSort.dir === dir ? "selected" : ""}>${esc(c.name)} ${dir > 0 ? "▲" : "▼"}</option>`)).join("")}</select>` : "";
  el.innerHTML = `<div class="tables">
    <div><button class="chip" data-tact="back">← All tables</button></div>
    <div class="evhead"><div class="gt">${esc(d.name)}</div>${d.description ? `<div class="muted">${esc(d.description)}</div>` : ""}
      <div class="gm"><span>${d.rows.toLocaleString()} rows</span><span>${d.columns.length} columns</span>
        <span class="bacts"><button class="chip" data-tact="rename">Rename</button><button class="chip" data-tact="deltable">Delete table</button></span></div></div>
    <div class="tbar"><button class="btn primary" data-tact="addrow">+ Add row</button><button class="btn" data-tact="addcol">+ Column</button>
      <a class="btn" href="${esc(co(tblUrl(d.slug, "/export.csv")))}" download>Export CSV</a><button class="btn" data-tact="import">Import CSV</button>
      <input id="tblFilter" type="search" placeholder="Filter rows…" value="${esc(UI.tblFilter || "")}">${sortSel}</div>
    <div id="tblBody">${tblBody(d)}</div></div>`;
  const f = $("#tblFilter", el);
  f.oninput = () => { UI.tblFilter = f.value; $("#tblBody").innerHTML = tblBody(UI.tblData); };
  const ss = $("#tblSortSel", el);
  if (ss) ss.onchange = () => { const [dir, ...col] = ss.value.split(":"); UI.tblSort = ss.value ? { col: col.join(":"), dir: Number(dir) } : null; $("#tblBody").innerHTML = tblBody(UI.tblData); };
  if (UI.tblFlash) { const id = UI.tblFlash; UI.tblFlash = null; setTimeout(() => flash(document.querySelector(`[data-trow="${CSS.escape(id)}"]`)), 60); }
}
function tblFieldFor(c, v) {
  const value = tblText(c, v);
  if (c.type === "choice") return { name: c.name, type: "select", label: c.name, value, options: [{ value: "", label: "—" }, ...c.options.map((o) => ({ value: o, label: o }))] };
  if (c.type === "bool") return { name: c.name, type: "select", label: c.name, value: value === "yes" ? "yes" : value === "no" ? "no" : "", options: [{ value: "", label: "—" }, { value: "yes", label: "yes" }, { value: "no", label: "no" }] };
  return { name: c.name, type: c.type === "date" ? "date" : "text", label: c.name + (c.private ? " (private)" : "") + (c.type === "link" ? " (workspace file path)" : ""), value };
}
function tblAddRow() {
  const d = UI.tblData; if (!d) return;
  if (!d.columns.length) { toast("Add a column first.", "error"); return; }
  form({ title: `Add a row to ${d.name}`, submit: "Add row", fields: d.columns.map((c) => tblFieldFor(c)),
    onSubmit: async (v) => {
      const fields = {}; Object.entries(v).forEach(([k, x]) => { if (x !== "") fields[k] = x; });
      if (!Object.keys(fields).length) { toast("Fill in at least one field.", "error"); throw new Error("empty"); }
      await post(tblUrl(d.slug, "/rows"), { fields });
      renderTables();
    } });
}
function tblColumnForm(c = null) {
  const d = UI.tblData; if (!d) return;
  form({ title: c ? `Column: ${c.name}` : "Add a column", submit: c ? "Save" : "Add column", fields: [
    { name: "name", label: "Name", value: c ? c.name : "", placeholder: "e.g. due date" },
    { name: "type", type: "select", label: "Type", value: c ? c.type : "text", options: Object.entries(TBL_TYPES).map(([value, label]) => ({ value, label })) },
    { name: "options", label: "Options (for a choice column, separated by |)", value: c ? c.options.join(" | ") : "", placeholder: "open | in progress | done" },
    { name: "private", type: "checkbox", label: "Private: hidden from workers, never in the feed, audit log or search", value: c ? c.private : false },
    ...(c ? [{ type: "info", text: "Changing the type converts every value; if one can't be converted, nothing changes and you're told which row." },
             { name: "remove", type: "checkbox", label: "Delete this column and its values", value: false }] : [])],
    onSubmit: async (v) => {
      if (c && v.remove) {
        if (!confirm(`Delete the column "${c.name}" and its values in every row? This can't be undone.`)) throw new Error("kept");
        await api("DELETE", tblUrl(d.slug, "/columns/" + encodeURIComponent(c.name)));
      } else {
        if (!v.name) { toast("Name the column.", "error"); throw new Error("empty"); }
        const body = { name: v.name, type: v.type, options: v.type === "choice" ? v.options.split("|").map((x) => x.trim()).filter(Boolean) : [], private: v.private };
        if (c) await api("PATCH", tblUrl(d.slug, "/columns/" + encodeURIComponent(c.name)), body);
        else await post(tblUrl(d.slug, "/columns"), body);
      }
      renderTables();
    } });
}
function tblNewTable() {
  form({ title: "New table", submit: "Create", fields: [
    { name: "name", label: "Name", placeholder: "e.g. orders" },
    { name: "description", label: "What it's for (optional)", placeholder: "e.g. Upscaling orders, one row per job" },
    { type: "info", text: "Columns, one per line: name:type. Types: text, number, date, bool, choice(a|b|c), link (a workspace file). Add :private to hide a column from workers." },
    { name: "columns", type: "textarea", label: "Columns", value: "customer\nprice:number\nstatus:choice(open|in progress|done)\ndue:date\nemail:text:private" }],
    onSubmit: async (v) => {
      if (!v.name) { toast("Name the table.", "error"); throw new Error("empty"); }
      const r = await post("/api/tables", { name: v.name, description: v.description, columns: v.columns });
      UI.tbl = r.slug; UI.tblSort = null; UI.tblFilter = "";
      renderTables();
    } });
}
// CSV import: pick or paste a CSV, see a preview (rows, errors, columns), then confirm. Nothing changes before Confirm.
function tblImport() {
  const d = UI.tbl ? UI.tblData : null;
  const m = $("#modal");
  m.innerHTML = `<form class="mbox"><h3>Import CSV</h3>
    <label>Into table<input name="table" value="${esc(d ? d.name : "")}" placeholder="an existing table, or a name for a new one"></label>
    <div class="hint">The first line names the columns. Into an existing table, columns are matched by name and the rest are skipped; a new table takes its columns (and their types) from the CSV. You'll see a preview before anything changes.</div>
    <label>CSV file<input name="file" type="file" accept=".csv,text/csv"></label>
    <label>…or paste it<textarea name="csv" placeholder="customer,price,status&#10;Ann,120,open"></textarea></label>
    <div class="foot"><button type="button" class="btn" data-close>Cancel</button><button class="btn primary">Preview</button></div></form>`;
  m.classList.add("open");
  const fm = $("form", m);
  fm.onsubmit = async (e) => {
    e.preventDefault();
    const table = fm.elements.table.value.trim();
    if (!table) { toast("Name the table to import into.", "error"); return; }
    const file = fm.elements.file.files[0];
    const text = file ? await file.text() : fm.elements.csv.value;
    if (!text.trim()) { toast("Pick a CSV file or paste one.", "error"); return; }
    let p;
    try { p = await post("/api/tables/import/preview", { table, csv: text }); } catch { return; }
    tblImportPreview(p, { table, csv: text });
  };
}
function tblImportPreview(p, src) {
  const cols = p.columns || [];
  const sample = (p.sample || []).map((r) => `<tr>${cols.map((c) => `<td>${esc(tblText(c, r[c.name]))}</td>`).join("")}</tr>`).join("");
  const m = $("#modal");
  m.innerHTML = `<div class="mbox wide"><h3>Import preview: ${esc(p.table)}${p.new ? " (new table)" : ""}</h3>
    <div><b>${p.count.toLocaleString()}</b> row${p.count === 1 ? "" : "s"} ready to import${p.error_count ? ` · <span class="red">${p.error_count} with errors, skipped</span>` : ""}${p.skipped_columns.length ? ` · columns skipped: ${esc(p.skipped_columns.join(", "))}` : ""}</div>
    ${p.problem ? `<div class="red">${esc(p.problem)}</div>` : ""}
    ${p.new ? `<div class="hint">A new table. Its column types are guessed from the values (phone numbers, zip codes and long ids stay text); change any of them, and the preview updates.</div>
      <div class="timptypes">${cols.map((c) => `<label>${esc(c.name)}<select data-timptype="${esc(c.name)}">${(p.types || []).map((t) => `<option value="${esc(t)}" ${t === c.type ? "selected" : ""}>${esc(t)}${p.guessed && p.guessed[c.name] === t ? " (guessed)" : ""}</option>`).join("")}</select></label>`).join("")}</div>`
      : `<div class="hint">Columns: ${cols.map((c) => esc(c.name) + " (" + esc(c.type) + (c.private ? ", private" : "") + ")").join(", ")}</div>`}
    ${p.errors.length ? `<details class="gnotes" open><summary>Errors</summary>${p.errors.map((x) => `<div>Line ${x.line}: ${esc(x.error)}</div>`).join("")}${p.error_count > p.errors.length ? `<div>…and ${p.error_count - p.errors.length} more</div>` : ""}</details>` : ""}
    ${sample ? `<div class="tgridwrap"><table class="tgrid"><thead><tr>${cols.map((c) => `<th>${esc(c.name)}</th>`).join("")}</tr></thead><tbody>${sample}</tbody></table></div>
      ${p.count > (p.sample || []).length ? `<div class="hint">First ${(p.sample || []).length} rows shown.</div>` : ""}` : ""}
    <div class="foot"><button type="button" class="btn" data-close>Cancel</button><button type="button" class="btn primary" id="tblImportGo" ${p.can_import ? "" : "disabled"}>Import ${p.count.toLocaleString()} row${p.count === 1 ? "" : "s"}</button></div></div>`;
  m.classList.add("open");
  m.querySelectorAll("[data-timptype]").forEach((sel) => sel.addEventListener("change", async () => {
    const types = {};
    m.querySelectorAll("[data-timptype]").forEach((s) => { types[s.dataset.timptype] = s.value; });
    try { tblImportPreview(await post("/api/tables/import/preview", { ...src, types }), src); }
    catch { sel.value = (cols.find((c) => c.name === sel.dataset.timptype) || {}).type || sel.value; }
  }));
  $("#tblImportGo").onclick = async (e) => {
    e.target.disabled = true;
    try {
      const r = await post("/api/tables/import/confirm", { token: p.token });
      closeModal();
      toast(`Imported ${r.added.toLocaleString()} rows into ${r.table.name}.`);
      UI.tbl = r.table.slug; UI.tblFilter = "";
      if (UI.view !== "tables") goView("tables"); else renderTables();
    } catch { e.target.disabled = false; }
  };
}
// Inline edit: click a cell, type, Enter (or leave the cell) saves, Escape cancels. A yes/no cell flips on click.
function tblEdit(td) {
  const d = UI.tblData, tr = td.closest("[data-trow]");
  if (!d || !tr || td.querySelector("input,select")) return;
  const c = d.columns.find((x) => x.name === td.dataset.tcell), r = d.row_list.find((x) => x.id === tr.dataset.trow);
  if (!c || !r) return;
  const save = async (value) => {
    UI.tblEditing = false;
    if (value === tblText(c, r.values[c.name])) { td.innerHTML = tblCell(c, r.values[c.name]); return; }
    try {
      const nr = await api("PATCH", tblUrl(d.slug, "/rows/" + encodeURIComponent(r.id)), { fields: { [c.name]: value } });
      r.values = nr.values; r.updated_ts = nr.updated_ts;
    } catch {}
    td.innerHTML = tblCell(c, r.values[c.name]);
  };
  if (c.type === "bool") { save(r.values[c.name] ? "no" : "yes"); return; }
  const cur = tblText(c, r.values[c.name]);
  td.innerHTML = c.type === "choice"
    ? `<select class="tedit"><option value="">—</option>${c.options.map((o) => `<option ${o === cur ? "selected" : ""}>${esc(o)}</option>`).join("")}</select>`
    : `<input class="tedit" type="${c.type === "date" ? "date" : "text"}" value="${esc(cur)}">`;
  const inp = td.querySelector(".tedit");
  UI.tblEditing = true;
  let done = false;
  const finish = (keep) => { if (done) return; done = true; if (keep) save(inp.value.trim()); else { UI.tblEditing = false; td.innerHTML = tblCell(c, r.values[c.name]); } };
  inp.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); finish(true); } else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); finish(false); } });
  inp.addEventListener("blur", () => finish(true));
  if (c.type === "choice") inp.addEventListener("change", () => finish(true));
  inp.focus();
}
document.addEventListener("click", (e) => {
  if (UI.view !== "tables") return;
  const srt = e.target.closest("[data-tsort]");
  if (srt) {
    const col = srt.dataset.tsort, s = UI.tblSort;
    UI.tblSort = !s || s.col !== col ? { col, dir: 1 } : s.dir > 0 ? { col, dir: -1 } : null;
    $("#tblBody").innerHTML = tblBody(UI.tblData); return;
  }
  const cb = e.target.closest("[data-tcol]");
  if (cb && UI.tblData) { tblColumnForm(UI.tblData.columns.find((c) => c.name === cb.dataset.tcol)); return; }
  const td = e.target.closest("[data-tcell]");
  if (td && !e.target.closest("a,input,select")) { tblEdit(td); return; }
  const b = e.target.closest("[data-tact]"); if (!b) return;
  const kind = b.dataset.tact, d = UI.tblData, card = b.closest("[data-tslug]"), tr = b.closest("[data-trow]");
  if (kind === "new") tblNewTable();
  else if (kind === "import") tblImport();
  else if (kind === "open" && card) { UI.tbl = card.dataset.tslug; UI.tblSort = null; UI.tblFilter = ""; renderTables(); }
  else if (kind === "back") { UI.tbl = null; UI.tblData = null; renderTables(); }
  else if (kind === "addrow") tblAddRow();
  else if (kind === "addcol") tblColumnForm();
  else if (kind === "rename" && d) form({ title: "Rename table", submit: "Save", fields: [
      { name: "name", label: "Name", value: d.name }, { name: "description", label: "What it's for", value: d.description }],
    onSubmit: async (v) => { await api("PATCH", tblUrl(d.slug), v); renderTables(); } });
  else if (kind === "deltable" && d && confirm(`Delete the table "${d.name}" and its ${d.rows.toLocaleString()} rows? Agents stop seeing it. (The file is kept in .workforce/tables/deleted.)`))
    api("DELETE", tblUrl(d.slug)).then(() => { UI.tbl = null; UI.tblData = null; renderTables(); }).catch(() => {});
  else if (kind === "delrow" && d && tr) {
    const r = d.row_list.find((x) => x.id === tr.dataset.trow); if (!r) return;
    const label = d.columns.filter((c) => !c.private).map((c) => tblText(c, r.values[c.name])).find(Boolean) || r.id;
    if (confirm(`Delete the row "${label}"?`))
      api("DELETE", tblUrl(d.slug, "/rows/" + encodeURIComponent(r.id))).then(() => renderTables()).catch(() => {});
  }
});
function tableAuditDetail(e) {
  const x = e.detail || {};
  const kv = (o) => Object.entries(o || {}).map(([k, v]) => `${k}=${v === null || v === undefined ? "—" : typeof v === "boolean" ? (v ? "yes" : "no") : v}`).join(", ");
  const bits = [];
  if (x.label) bits.push(x.label);
  if (x.fields) bits.push(kv(x.fields));
  if (x.before && x.after && typeof x.before === "object") bits.push(`${kv(x.before) || "—"} → ${kv(x.after) || "—"}`);
  else if (x.before && x.after) bits.push(`${x.before} → ${x.after}`);
  if (x.column) bits.push(x.column);
  if (x.columns) bits.push(x.columns.join(", "));
  if (x.rows !== undefined) bits.push(`${x.rows} rows${x.new_table ? " (new table)" : ""}`);
  const t = bits.join(" · ");
  return esc(t.length > 220 ? t.slice(0, 220) + "…" : t);
}

// ------------------------------------------------------------------ Quit: save everything and close Workforce
async function quitWorkforce() {
  if (!confirm("Quit Workforce?\n\nEverything is saved. Agents stop, and pick up where they left off next time you start Workforce.\n\nOllama and ComfyUI on this computer close too.")) return;
  try {
    const r = await fetch("/api/quit", { method: "POST" });
    const d = await r.json().catch(() => ({}));
    if (!r.ok || !d.ok) { alert(d.error || d.detail || "Workforce couldn't quit."); return; }
  } catch (e) { /* the server may already be gone */ }
  UI.wsGen++;                                   // stop reconnecting to a server that has shut down
  if (UI.ws) { try { UI.ws.close(); } catch {} }
  const cover = document.createElement("div");
  cover.style.cssText = "position:fixed;inset:0;z-index:99999;display:grid;place-items:center;text-align:center;" +
    "font:16px system-ui;color:#cbd5e1;background:#0b1020";
  cover.innerHTML = `<div><div style="font-size:22px;font-weight:700;margin-bottom:8px">Workforce is closed</div>
    Everything was saved. Ollama and ComfyUI are closing too. Start it again with the Workforce shortcut.<br>You can close this tab.</div>`;
  document.body.appendChild(cover);
}

// ---------------------------------------------------------------- directive task tree
const TASK_LABEL = { pending: "unassigned", queued: "queued", in_progress: "in progress", blocked: "blocked", done: "done", failed: "failed", cancelled: "cancelled" };
function treeNode(n) {
  const kids = n.children || [];
  const head = `<span class="tstat ${esc(n.status)}">${esc(TASK_LABEL[n.status] || n.status)}</span> <b>${esc(n.title)}</b>
    <span class="muted">${esc(n.assignee || "nobody")} · from ${esc(n.assigned_by === "human" ? "you" : n.assigned_by_name || "")}${n.tokens_total ? " · " + fmtTok(n.tokens_total) + " tok" : ""}</span>`;
  if (!kids.length) return `<div class="tnode leaf ${esc(n.status)}">${head}</div>`;
  return `<details class="tnode ${esc(n.status)}" open><summary>${head} <span class="muted">· ${kids.length} sub</span></summary>${kids.map(treeNode).join("")}</details>`;
}
async function openDirectiveTree(id) {
  const company = UI.company;
  let r;
  try { r = await api("GET", `/api/directives/${encodeURIComponent(id)}/tree`); } catch { return; }
  if (company !== UI.company) return;
  const d = r.directive, tot = r.totals;
  const m = $("#modal");
  m.innerHTML = `<div class="mbox wide dtree"><h3>Directive task tree</h3>
    <div class="box">${esc(d.text.length > 600 ? d.text.slice(0, 600) + "…" : d.text)}</div>
    ${d.origin_text ? `<div class="hint">Brief written from your request: ${esc(d.origin_text.slice(0, 200))}</div>` : ""}
    ${r.plan ? planBlock(r.plan, true) : ""}
    <div class="muted">${d.status === "closed" ? "✓ closed" : "open"} · owner ${esc(d.to)} · ${tot.done}/${tot.tasks} tasks done${tot.open ? ` · ${tot.open} open` : ""}${tot.failed ? ` · <span class="red">${tot.failed} failed</span>` : ""}${tot.tokens ? ` · ${fmtTok(tot.tokens)} tokens` : ""}${d.briefs.length ? ` · includes ${d.briefs.length} brief${d.briefs.length > 1 ? "s" : ""}` : ""}</div>
    <div class="ttree">${r.tasks.length ? r.tasks.map(treeNode).join("") : `<div class="empty">No tasks yet. Leadership is still planning it.</div>`}</div>
    <div class="foot"><button type="button" class="btn" data-close>Close</button></div></div>`;
  m.classList.add("open");
}

// ---------------------------------------------------------------- audit tab
const AUDIT_ACTIONS = { model: "Model changed", lesson_retire: "Lesson retired", lesson_edit: "Lesson edited", lesson_revert: "Lesson reverted", lesson_pin: "Lesson pinned", shared_lesson_suggest: "Lesson suggested for all businesses", shared_lesson_add: "Lesson shared", shared_lesson_approve: "Shared lesson approved", shared_lesson_decline: "Shared lesson declined", shared_lesson_retire: "Lesson no longer shared", shared_lesson_edit: "Shared lesson edited",  gpu_reserve: "GPU reserved", brain_add: "Shared fact added", brain_edit: "Shared fact edited", brain_approve: "Shared fact approved", brain_delete: "Shared fact deleted", goal_add: "Goal added", goal_edit: "Goal edited", goal_progress: "Goal progress", goal_delete: "Goal deleted", memory_cleanup: "Memory clean-up", memory_undo: "Memory clean-up undone", import_template: "Imported from template", hire: "Hired", fire: "Fired", move: "Moved", promote: "Promoted", insert_layer: "New layer", coach: "Coached",
  tier: "Default model changed", restart: "Restarted", compact: "Work summarized", pause: "Paused", resume: "Resumed", retry: "Retried",
  directive: "Request", brief: "Brief", directive_closed: "Request closed", answer: "Answered", cancel_task: "Task cancelled",
  reassign_task: "Task reassigned", pip_open: "Improvement plan", pip_passed: "Plan passed", pip_failed: "Plan failed", auto_recover: "Auto-recovery", budget: "Budget", budget_stop: "Budget stop", claude_budget: "Claude budget", brain_mode: "Model selection",
  approve_output: "Output approved", reject_output: "Output rejected",
  guardrail_add: "Guardrail added", guardrail_edit: "Guardrail changed", guardrail_delete: "Guardrail deleted", guardrail_defaults: "Built-in guardrails", guardrail_allow: "Guardrail word allowed", guardrail_unallow: "Guardrail word un-allowed",
  plan_submit: "Plan submitted", plan_answer: "Plan answered", roadmap_ask: "Roadmap sent to you", roadmap_answer: "Roadmap answered",
  eval_set_add: "Eval set added", eval_set_edit: "Eval set edited", eval_set_delete: "Eval set deleted", eval_case_add: "Eval case added",
  eval_case_edit: "Eval case edited", eval_case_delete: "Eval case deleted", eval_run: "Eval run", eval_cancel: "Eval run cancelled",
  table_create: "Table made", table_edit: "Table renamed", table_delete: "Table deleted", table_column_add: "Table column added",
  table_column_edit: "Table column changed", table_column_delete: "Table column deleted", table_row_add: "Table row added",
  table_row_edit: "Table row edited", table_row_delete: "Table row deleted", table_import: "Table CSV import", table_export: "Table CSV export" };
function auditQuery() {
  const q = new URLSearchParams();
  if (UI.auditAgent) q.set("agent", UI.auditAgent);
  if (UI.auditAction) q.set("action", UI.auditAction);
  return q.toString();
}
function auditSummary(e) {
  const x = e.detail || {};
  if (e.action === "tier") return esc(displayModel(x.before) + " to " + displayModel(x.after));
  if (e.action === "model") return esc(x.before + " to " + x.after);
  if (x.reason || x.title || x.answer) return esc(plainText(String(x.reason || x.title || x.answer)).slice(0, 180)
    + (x.assists ? " · assistant to " + nameOf(x.assists) : ""));
  if (typeof x.before === "object" || typeof x.after === "object") return "Settings updated";
  return auditDetail(e);
}
function auditDetail(e) {
  const x = e.detail || {};
  const who = (id) => id ? (id === "human" ? "you" : nameOf(id)) : "top level";
  const cut = (v) => { const t = typeof v === "string" ? v : JSON.stringify(v); return t.length > 160 ? t.slice(0, 160) + "…" : t; };
  if (String(e.action || "").startsWith("goal_")) return goalAuditDetail(x);
  if (String(e.action || "").startsWith("table_")) return tableAuditDetail(e);
  if (e.action === "lesson_revert") return esc(`back to v${x.v}${x.restored ? ", restored to the playbook" : ""}: ${cut(x.after ?? "")}`);
  if (e.action === "lesson_pin") return esc(x.pinned ? "pinned" : "unpinned");
  if (e.action === "eval_run") {
    const pts = x.change === null || x.change === undefined ? "" : ` (${x.change > 0 ? "+" : ""}${Math.round(100 * x.change)} pts)`;
    const nf = (x.newly_failing || []).length ? ` · newly failing: ${x.newly_failing.join(", ")}` : "";
    return esc(`${x.passed}/${x.graded} passed on ${x.tier}${pts}${nf}${x.status && x.status !== "done" ? ` · ${x.status}` : ""}${x.note ? ` · ${x.note}` : ""}`);
  }
  if ("before" in x && "after" in x) {
    const b = e.action === "move" || e.action === "reassign_task" ? who(x.before) : cut(x.before ?? "—");
    const a = e.action === "move" || e.action === "reassign_task" ? who(x.after) : cut(x.after ?? "—");
    return `${esc(b || "(none)")} → ${esc(a || "(none)")}${x.reason ? " · " + esc(cut(x.reason)) : ""}${x.assists ? esc(" · assistant to " + nameOf(x.assists)) : ""}`;
  }
  const bits = [];
  if (x.reason) bits.push(cut(x.reason));
  if (x.title) bits.push(cut(x.title));
  if (x.answer) bits.push("“" + cut(x.answer) + "”");
  if (x.to_id) bits.push("to " + who(x.to_id));
  if (x.how) bits.push(x.how);
  return esc(bits.join(" · "));
}
async function renderAudit() {
  const el = $("#view-audit");
  if (!el) return;
  let r;
  try {
    const res = await fetch("/api/audit?limit=500" + (auditQuery() ? "&" + auditQuery() : ""), { headers: coHeaders() });
    if (res.ok) r = await res.json();
  } catch {}
  if (!r) { el.innerHTML = `<div class="empty">The audit log isn't available yet.</div>`; return; }
  const people = Object.values(S.agents).sort((a, b) => (alive(b) - alive(a)) || a.name.localeCompare(b.name));
  const opt = (v, label, cur) => `<option value="${esc(v)}" ${v === cur ? "selected" : ""}>${esc(label)}</option>`;
  const tools = `<div class="audbar"><span class="section-h">Audit log</span>
    <select id="audAgent" title="Who did it, or who it was done to">${opt("", "Everyone", UI.auditAgent || "")}${opt("human", "You", UI.auditAgent || "")}${opt("system", "Workforce (automatic)", UI.auditAgent || "")}
      ${people.map((a) => opt(a.id, who(a) + (alive(a) ? "" : " · fired"), UI.auditAgent || "")).join("")}</select>
    <select id="audAction" title="Kind of action">${opt("", "All actions", UI.auditAction || "")}${Object.entries(AUDIT_ACTIONS).map(([k, v]) => opt(k, v, UI.auditAction || "")).join("")}</select>
    <a class="btn small" href="${esc(co("/api/audit.csv" + (auditQuery() ? "?" + auditQuery() : "")))}" download="workforce-audit.csv" title="Download what's shown, as a spreadsheet">⬇ CSV</a></div>`;
  const rows = r.entries.map((e) => `<tr><td title="${esc(new Date(e.ts * 1000).toLocaleString())}">${dayHhmm(e.ts)}</td>
    <td>${esc(e.actor.id === "human" ? "You" : e.actor.id === "system" ? "Workforce" : plainText(e.actor.name))}</td>
    <td><span class="badge">${esc(AUDIT_ACTIONS[e.action] || e.action.replaceAll("_", " "))}</span></td>
    <td>${e.action.startsWith("directive") || e.action === "brief" || e.action.startsWith("plan_") ? `<a href="#" data-dtree="${esc(e.entity.id)}">${esc(plainText(e.entity.name))}</a>` : esc(plainText(e.entity.name))}</td>
    <td class="auddet">${auditSummary(e)}${exactDetails(JSON.stringify(e, null, 2))}</td></tr>`).join("");
  const html = `${tools}<p class="muted">See who changed what, newest first. Open Details for the exact record.</p>
    ${rows ? `<table class="grid audit"><thead><tr><th>When</th><th>Who</th><th>Action</th><th>On</th><th>Details</th></tr></thead><tbody>${rows}</tbody></table>`
      : `<div class="empty">Nothing recorded${UI.auditAgent || UI.auditAction ? " for this filter" : " yet"}.</div>`}`;
  if (el.dataset.h === html) return;
  el.innerHTML = html; el.dataset.h = html;
  const ag = $("#audAgent"), ac = $("#audAction");
  if (ag) ag.onchange = () => { UI.auditAgent = ag.value; renderAudit(); };
  if (ac) ac.onchange = () => { UI.auditAction = ac.value; renderAudit(); };
}

// ---------------------------------------------------------------- render: gallery (what the team made)
// Every file an agent writes through Workforce's tools shows up here. Ask for changes: what
// you say goes back to whoever made it as a follow-up task. Approve and Set aside are in the opened output. Works on a
// phone: in the picture viewer, swipe between pictures.
const GAL_ICON = { pdf: "📕", html: "🌐", text: "📝", other: "📄", image: "🖼" };
const galState = () => UI.gal || (UI.gal = { status: "", agent: "", task: "", images: false });
function galQuery() {
  const g = galState(), q = new URLSearchParams({ limit: "300" });
  if (g.status) q.set("status", g.status);
  if (g.agent) q.set("agent", g.agent);
  if (g.task) q.set("task", g.task);
  if (g.images) q.set("kind", "image");
  return q.toString();
}
// The buttons for one output; where = "lb" (picture viewer), "modal" (preview) or a tile index.
function outputComments(a) {
  const comments = a.comments || [];
  if (!comments.length) return "";
  return `<details class="outputComments"><summary>Comments (${comments.length})</summary>
    ${comments.slice().reverse().map((c) => `<div><time>${feedTime(c.ts)}</time><p>${esc(c.text)}</p></div>`).join("")}</details>`;
}

const outputDrafts = new Map();
function outputDialog(a, comment, send) {
  const dialog = document.createElement("dialog");
  dialog.className = "outputDialog";
  dialog.setAttribute("aria-labelledby", "outputTitle");
  dialog.innerHTML = `<form>
    <h3 id="outputTitle">${comment ? "Ask for changes" : "Approve this output?"}</h3>
    <b>${esc(a.path)}</b>
    ${comment ? `<label>What should ${esc(a.agent_name || "the creator")} change?
      <textarea autofocus required rows="4" name="comment" data-draft="output|${esc(draftKey(a.path))}"></textarea></label>
      <small>It goes back to whoever made it.</small>`
    : `<label><input type="checkbox" name="aside"> Set aside the other ${a.alternatives.length}</label>
      <small>These files will stay available under Set aside.</small>
      <ul>${a.alternatives.map((path) => `<li>${esc(path)}</li>`).join("")}</ul>`}
    <div role="alert"></div>
    <div class="row"><button class="btn" type="button">Cancel</button>
      <button class="btn primary" type="submit">${comment ? "Send" : "Approve"}</button></div>
  </form>`;
  document.body.appendChild(dialog);
  const form = dialog.querySelector("form");
  const cancel = form.querySelector('[type="button"]');
  cancel.onclick = () => dialog.close();
  dialog.onclose = () => dialog.remove();
  dialog.oncancel = (event) => { if (cancel.disabled) event.preventDefault(); };
  dialog.onkeydown = (event) => event.stopPropagation();
  const company = UI.company;
  const key = draftKey(a.path, company);
  if (comment) {
    const field = form.elements.namedItem("comment");
    field.value = outputDrafts.get(key) || "";
    field.oninput = () => field.value ? outputDrafts.set(key, field.value) : outputDrafts.delete(key);
  }
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (cancel.disabled) return;
    const data = new FormData(form);
    const error = form.querySelector('[role="alert"]');
    const text = String(data.get("comment") || "").trim();
    if (comment && !text) { error.textContent = "Type your comment first."; return; }
    if (UI.company !== company) { error.textContent = "Business changed. Reopen the output."; return; }
    for (const control of form.elements) control.disabled = true;
    try {
      await send(comment ? text : data.has("aside") ? a.alternatives : []);
      dialog.close();
    } catch (err) {
      error.textContent = err.message;
      for (const control of form.elements) control.disabled = false;
    }
  };
  dialog.showModal();
}

document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-output-action]");
  if (!button) return;
  event.stopPropagation();
  const where = button.dataset.where;
  const a = where === "lb" ? LB.arts?.[LB.i] : where === "modal" ? UI.galModal : UI.galItems?.[Number(where)];
  if (!a) return;
  const company = UI.company;
  const comment = button.dataset.outputAction === "comment";
  const undo = a.status === "aside";
  const send = async (text) => {
    if (button.disabled) return;
    button.disabled = true;
    try {
      const result = comment ? await post("/api/artifacts/comment", {path: a.path, text})
        : await post("/api/artifacts/aside", {paths: [a.path], undo});
      if (comment) { outputDrafts.delete(draftKey(a.path, company)); Drafts.clear("output|" + draftKey(a.path, company)); }
      if (company !== UI.company) return;
      if (where === "modal" && UI.galModal === a) closeModal();
      if (where === "lb" && LB.arts?.[LB.i] === a) closeLightbox();
      await renderGallery(true);
      const hint = $("#view-gallery .outputHint");
      if (hint && UI.company === company) hint.textContent = comment
        ? `Change request sent to ${result.assignee_name || "the creator"}.`
        : undo ? "Put back." : "Set aside. The file is still available.";
    } finally { button.disabled = false; }
  };
  if (comment) outputDialog(a, true, send);
  else send().catch(() => {});
}, true);

function galActs(a, where) {
  const st = a.status === "aside" ? '<span class="abadge">Set aside</span>'
    : a.status === "commented" ? '<span class="abadge">Changes requested</span>'
    : a.status === "approved" ? `<span class="abadge approved">✓ Approved</span>`
    : a.status === "rejected" ? `<span class="abadge rejected" title="${esc(a.reason)}">✕ Rejected${a.reason ? `: ${esc(a.reason.slice(0, 80))}` : ""}</span>` : "";
  const cap = where === "lb" ? `<span class="lb-who">${esc(a.agent_name || "")}${a.task_title ? " · " + esc(a.task_title) : ""}</span>` : "";
  const ask = `<button class="btn" type="button" data-output-action="comment" data-where="${esc(where)}" ${a.exists ? "" : "disabled"}>Ask for changes</button>`;
  const aside = `<button class="btn" type="button" data-output-action="aside" data-where="${esc(where)}">${a.status === "aside" ? "Put back" : "Set aside"}</button>`;
  // Nothing waits for a decision here, so a tile only offers a change. The rest is where you've opened the output.
  const all = where === "lb" || where === "modal";
  return `${cap}${st}${outputComments(a)}<span class="aacts">${all || a.status === "aside" ? aside : ""}${a.status === "aside" && !all ? "" : ask}${all
    ? `<button type="button" class="btn ok" data-gok="${esc(where)}" ${a.status === "approved" ? "disabled" : ""}>Approve</button>` : ""}</span>`;
}
// Guardrail findings on an output: risky words found in the file (trademarks, claims, personal data, placeholders).
const galFindings = (a) => a.findings || [];
function galFindText(a, n = 6) {
  const fs = galFindings(a);
  return fs.slice(0, n).map((f) => `${f.severity === "block" ? "BLOCK" : "warn"}: '${f.match}' (line ${f.line}, ${f.rule})`).join("\n") + (fs.length > n ? `\n…and ${fs.length - n} more` : "");
}
function galFindBlock(a) {
  const fs = galFindings(a);
  if (!fs.length) return "";
  return `<details class="gfind"><summary>⚠ ${fs.length} guardrail finding${fs.length > 1 ? "s" : ""}</summary><ul>${fs.slice(0, 12).map((f) =>
    `<li class="${f.severity === "block" ? "blk" : ""}"><b>${esc(f.match)}</b> <span class="muted">line ${f.line} · ${esc(f.rule)}</span><div class="hint">${esc(f.why)}</div></li>`).join("")}</ul></details>`;
}
function galTile(a, i) {
  const name = baseName(a.path);
  const thumb = a.kind === "image" && a.exists
    ? `<img src="${esc(imgUrl(a.path))}&v=${Math.round(a.ts)}" loading="lazy" alt="${esc(name)}">`
    : `<span class="galicon">${GAL_ICON[a.kind] || "📄"}<b>${esc(String(a.kind).toUpperCase())}</b></span>`;
  return `<div class="atile st-${esc(a.status)}">
    <button type="button" class="athumb" data-gopen="${i}" title="${esc(a.path)}"${a.exists ? "" : " disabled"}>${thumb}</button>
    <div class="ameta"><b title="${esc(a.path)}">${galFindings(a).length ? `<span class="gwarn" title="${esc(galFindText(a))}">⚠</span> ` : ""}${esc(name)}</b>
      <span class="hint">${esc(a.agent_name || "unknown")} · ${ago(a.ts)} ago${a.exists ? "" : " · file is gone"}</span>
      ${a.task_title ? `<span class="hint atask" title="${esc(a.task_id)}">${esc(a.task_title)}</span>` : ""}${galFindBlock(a)}</div>
    <div class="arow">${galActs(a, String(i))}</div></div>`;
}
function showReviewCount(outputs = UI.pendingOutputs || 0) {
  UI.pendingOutputs = outputs;
  updateNeeds();
  const facts = (S.brain || []).filter(c => c.status === "suggested").length;
  const shared = (S.shared || []).filter(c => c.status === "suggested").length;
  document.querySelectorAll(".reviewCount").forEach((badge) => {
    const kind = badge.dataset.review;
    // outputs don't wait for the boss, so they aren't counted
    const count = kind === "facts" ? facts : kind === "shared" ? shared : kind === "all" ? facts + shared : 0;
    badge.hidden = !count;
    badge.textContent = count || "";
    const noun = kind === "facts" ? "suggested fact" : kind === "shared" ? "suggested lesson" : "item";
    badge.title = count + " " + noun + (count === 1 ? "" : "s") + " to review";
    badge.setAttribute("aria-label", badge.title);
  });
}
async function refreshReviewCount() {
  const company = UI.company;
  const request = UI.countRequest = (UI.countRequest || 0) + 1;
  try {
    // Facet counts cover all outputs even when only one row is fetched.
    const res = await fetch("/api/artifacts?limit=1&status=new", { headers: coHeaders(company) });
    if (!res.ok) return;
    const data = await res.json();
    if (company === UI.company && request === UI.countRequest) showReviewCount(data.counts?.new || 0);
  } catch { /* Leave the last known count until the next snapshot or output event. */ }
}
async function renderGallery(force) {
  const el = $("#view-gallery");
  if (!el) return;
  const g = galState();
  const co0 = UI.company;
  const seq = UI.gallerySeq = (UI.gallerySeq || 0) + 1;
  let r;
  try {
    const res = await fetch("/api/artifacts?" + galQuery(), { headers: coHeaders() });
    if (res.ok) r = await res.json();
  } catch {}
  if (UI.company !== co0 || seq !== UI.gallerySeq) return;
  if (!r) { el.dataset.h = ""; el.innerHTML = `<div class="empty">The gallery isn't available yet.</div>`; return; }
  UI.countRequest = (UI.countRequest || 0) + 1;
  showReviewCount(r.counts?.new || 0);
  UI.galItems = r.artifacts || [];
  const c = r.counts || {}, total = Object.values(c).reduce((sum, n) => sum + n, 0);
  UI.outputReview = "commented" in c && "aside" in c;
  const opt = (v, label, cur) => `<option value="${esc(v)}" ${v === cur ? "selected" : ""}>${esc(label)}</option>`;
  const bar = `<p class="outputHint" role="status">Everything your team made. Nothing here waits for you: open one to look, or ask for changes.</p><div class="galbar">
    <select id="galStatus" title="Status">${opt("", `All (${total})`, g.status)}${opt("new", `No answer from you (${c.new || 0})`, g.status)}${UI.outputReview ? opt("commented", `Changes requested (${c.commented})`, g.status) + opt("aside", `Set aside (${c.aside})`, g.status) : ""}${opt("approved", `Approved (${c.approved || 0})`, g.status)}${opt("rejected", `Rejected (${c.rejected || 0})`, g.status)}</select>
    <select id="galAgent" title="Who made it">${opt("", "Everyone", g.agent)}${(r.agents || []).map((a) => opt(a.id, a.name, g.agent)).join("")}</select>
    <select id="galTask" title="For which task">${opt("", "All tasks", g.task)}${(r.tasks || []).map((t) => opt(t.id, t.title, g.task)).join("")}</select>
    <label class="galimg"><input type="checkbox" id="galImages" ${g.images ? "checked" : ""}> Images only</label></div>`;
  const grid = UI.galItems.length ? `<div class="agrid">${UI.galItems.map(galTile).join("")}</div>`
    : `<div class="empty">${total ? "Nothing matches this filter." : "No outputs yet. Files your team writes (pictures, PDFs, pages, documents) show up here."}</div>`;
  const html = bar + grid;
  if (!force && el.dataset.h === html) return;
  el.innerHTML = html; el.dataset.h = html;
  const on = (id, fn) => { const x = $("#" + id); if (x) x.onchange = () => { fn(x); renderGallery(true); }; };
  on("galStatus", (x) => (g.status = x.value));
  on("galAgent", (x) => (g.agent = x.value));
  on("galTask", (x) => (g.task = x.value));
  on("galImages", (x) => (g.images = x.checked));
}
async function galApprove(a, inViewer, aside = null) {
  if (!a) return;
  if (aside === null && UI.outputReview && a.alternatives?.length) {
    return outputDialog(a, false, (paths) => galApprove(a, inViewer, paths));
  }
  if (galFindings(a).length && !confirm(`${baseName(a.path)} has guardrail findings:\n\n${galFindText(a)}\n\nApprove anyway?`)) return;
  try {
    await post("/api/artifacts/approve", { paths: [a.path], aside: aside || [] });
  } catch (error) { if (aside !== null) throw error; return; }
  if (inViewer && aside?.length && LB.arts) {
    for (const item of LB.arts) if (aside.includes(item.path)) item.status = "aside";
  }
  a.status = "approved"; a.reason = "";
  if (inViewer) {
    if (aside?.length) closeLightbox();
    else if (LB.arts && LB.i < LB.arts.length - 1) lbStep(1);
    else showLightbox();
  }
  else toast(`Approved ${baseName(a.path)}`, "report");
  renderGallery(true);
}
function galPreview(a, biz) {   // biz: a file from a link in another business's card (previewFile); no Approve / Reject on those
  const url = imgUrl(a.path, biz);
  if (a.kind === "image") {
    const pics = (UI.galItems || []).filter((x) => x.kind === "image" && x.exists);
    openLightbox(pics.map((x) => x.path), Math.max(0, pics.indexOf(a)), pics);
    return;
  }
  if (a.kind === "pdf") { window.open(url, "_blank", "noopener"); return; }
  const m = $("#modal");
  if (!m) return;
  // Pages show in a sandboxed frame (no scripts, its own origin): nothing in them runs as the dashboard.
  const body = a.kind === "html" ? `<iframe class="galframe" id="galFrame" sandbox title="${esc(baseName(a.path))}"></iframe>`
    : a.kind === "text" ? `<div class="galtext" id="galText">Loading...</div>` : `<div class="hint">No preview for this kind of file. Download it to open it.</div>`;
  m.innerHTML = `<div class="mbox galbox"><h3>${esc(baseName(a.path))}</h3><div class="hint">${esc(a.path)} · ${esc(a.agent_name || "")}</div>${galFindBlock(a).replace("<details ", "<details open ")}${body}
    <div class="foot"><a class="btn" href="${esc(co("/api/file/download?path=" + encodeURIComponent(a.path), biz))}">Download</a>
      <button type="button" class="btn" data-close>Close</button>${a.status ? galActs(a, "modal") : ""}</div></div>`;
  m.classList.add("open");
  UI.galModal = a;
  const preview = $("#galText"), frame = $("#galFrame");
  if (a.kind === "text" || a.kind === "html") fetch(url, { headers: coHeaders(biz) }).then((r) => r.ok ? r.text() : "(cannot read)")
    .then((t) => {
      if (preview?.isConnected) preview.innerHTML = textPreview(a.path, t, biz);
      if (frame?.isConnected) frame.srcdoc = t.slice(0, 2000000);
    }).catch(() => {
      if (preview?.isConnected) preview.textContent = "Could not load the preview. Close it and try again.";
    });
}
if ($("#view-gallery")) $("#view-gallery").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-gopen]");
  if (!b) return;
  const items = UI.galItems || [];
  return galPreview(items[+b.dataset.gopen]);
});
// Approve inside the picture viewer and the preview window.
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-gok='lb'],[data-gok='modal']");
  if (!b) return;
  e.stopPropagation();
  if (b.dataset.gok === "lb") galApprove(LB.arts && LB.arts[LB.i], true);
  else { const a = UI.galModal; closeModal(); galApprove(a, false); }
}, true);
document.addEventListener("keydown", (e) => {
  const box = $("#lightbox");
  if (!box || box.hidden || !LB.arts || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === "a" || e.key === "A") galApprove(LB.arts[LB.i], true);
});
function lbActs() {
  let el = $("#lbActs");
  const box = $("#lightbox");
  if (!el && box) { el = document.createElement("div"); el.id = "lbActs"; el.className = "lb-acts"; el.hidden = true; box.appendChild(el); }
  return el;
}

// Compute strip: reserve the GPUs, or end a reservation.
document.addEventListener("click", async (e) => {
  if (e.target.closest("[data-gpu-reserve]")) {
    const m = prompt("Reserve the graphics card for how many minutes? Local model and image jobs wait until then.", "30");
    if (!m || !(+m > 0)) return;
    const why = prompt("What for? (shown to the team)", "boss is using the GPU") || "";
    await post("/api/gpu/reserve", { minutes: +m, why });
  } else if (e.target.closest("[data-gpu-release]")) {
    await post("/api/gpu/reserve", { minutes: 0 });
  }
});

// ---------------------------------------------------------------- search (search.py): one box for everything
const SK_ORDER = ["task", "file", "artifact", "directive", "question", "feed", "brain", "lesson", "row", "agent"];
const SK_LABEL = { task: "Tasks", file: "Files", artifact: "Outputs (Gallery)", directive: "Directives", question: "Questions", feed: "Feed", brain: "Shared facts", lesson: "Playbook", row: "Table rows", agent: "Staff" };
const SR = { q: "", words: [], hits: [], flat: [], sel: 0, seq: 0, all: false, timer: null, err: false };
// Highlight the query's words in plain text: every piece is escaped on its own, and only our <mark> tags are added.
function hlText(text, words) {
  const s = String(text ?? "");
  const low = s.toLowerCase(), marks = [];
  if (low.length === s.length) for (const w of words || []) {
    if (!w) continue;
    for (let i = low.indexOf(w); i >= 0; i = low.indexOf(w, i + w.length)) marks.push([i, i + w.length]);
  }
  if (!marks.length) return esc(s);
  marks.sort((a, b) => a[0] - b[0]);
  let out = "", at = 0;
  for (const [a, b] of marks) {
    if (b <= at) continue;
    const from = Math.max(a, at);
    out += esc(s.slice(at, from)) + "<mark>" + esc(s.slice(from, b)) + "</mark>";
    at = b;
  }
  return out + esc(s.slice(at));
}
const isPhone = () => { const n = $("#mnav"); return !!n && getComputedStyle(n).display !== "none"; };
function srShow() {
  const box = $("#sresults");
  if (!box) return;
  box.hidden = false;
  if (isPhone()) document.body.style.setProperty("--shdr", Math.round($("header").getBoundingClientRect().bottom) + "px");
}
function srClose() {
  const box = $("#sresults");
  if (box) box.hidden = true;
  document.body.classList.remove("searching");
}
function srFocus() {
  document.body.classList.add("searching");
  const inp = $("#searchBox");
  if (!inp) return;
  inp.focus(); inp.select();
  srShow(); renderSearch();
}
async function runSearch() {
  const q = $("#searchBox").value.trim();
  SR.q = q;
  if (!q) { SR.hits = []; SR.words = []; renderSearch(); return; }
  const seq = ++SR.seq, params = new URLSearchParams({ q, limit: "60" });
  if (SR.all) params.set("all_companies", "1");
  let r = null;
  try { const res = await fetch("/api/search?" + params, { headers: coHeaders() }); if (res.ok) r = await res.json(); } catch {}
  if (seq !== SR.seq) return;                       // a newer search already started
  SR.err = !r; SR.hits = r ? r.hits || [] : []; SR.words = r ? r.words || [] : []; SR.sel = 0;
  renderSearch();
}
function renderSearch() {
  const box = $("#sresults");
  if (!box || box.hidden) return;
  const several = (UI.companies || []).filter((c) => !c.archived).length > 1;
  const head = `<div class="shead"><span>${!SR.q ? "Type to search" : SR.err ? "Search isn't available right now" : `${SR.hits.length}${SR.hits.length >= 60 ? "+" : ""} result${SR.hits.length === 1 ? "" : "s"}`}</span>
    ${several ? `<label class="sall"><input type="checkbox" id="sAll" ${SR.all ? "checked" : ""}> All businesses</label>` : ""}
    <button type="button" class="x" data-sclose aria-label="Close search">×</button></div>`;
  if (!SR.q) {
    box.innerHTML = head + `<div class="shint">Find anything: tasks, files and what's in them, outputs, directives, questions and answers, the feed, shared facts, lessons and staff. Every word must appear.<br><kbd>/</kbd> or <kbd>Ctrl</kbd>+<kbd>K</kbd> jumps here; <kbd>↑</kbd><kbd>↓</kbd> and <kbd>Enter</kbd> open a result.</div>`;
    SR.flat = [];
    return;
  }
  const groups = SK_ORDER.map((k) => [k, SR.hits.filter((h) => h.kind === k)]).filter(([, l]) => l.length);
  SR.flat = groups.flatMap(([, l]) => l);
  if (SR.sel >= SR.flat.length) SR.sel = 0;
  let i = 0;
  const row = (h) => {
    const n = i++;
    const meta = [SR.all && h.company ? h.company : "", h.who || "", h.status && !["active", "idle"].includes(h.status) ? h.status : "",
                  h.ts ? ago(h.ts) + " ago" : ""].filter(Boolean).map(esc).join(" · ");
    return `<button type="button" class="shit${n === SR.sel ? " on" : ""}" data-shit="${n}">
      <span class="sh1">${hlText(h.title, SR.words)}</span>
      ${h.snippet && h.snippet !== h.title ? `<span class="sh2">${hlText(h.snippet, SR.words)}</span>` : ""}
      ${meta ? `<span class="sh3">${meta}</span>` : ""}</button>`;
  };
  box.innerHTML = head + (groups.length ? groups.map(([k, l]) => `<div class="sgroup"><h4>${esc(SK_LABEL[k] || k)} <span>${l.length}</span></h4>${l.map(row).join("")}</div>`).join("")
    : `<div class="shint">Nothing matches "${esc(SR.q)}".${SR.all || !several ? "" : " Try All businesses."}</div>`);
}
// Show a view the same way its tab (or, on a phone, the bottom bar) does; when it's already showing, draw it again.
function goView(v) {
  const was = UI.view;
  if (isPhone()) { const b = document.querySelector(`[data-mview="${v}"]`); if (b) b.click(); }
  const tab = document.querySelector(`.tab[data-view="${v}"]`);
  if (UI.view !== v && tab) { tab.click(); return; }
  if (was !== v) return;                            // the bottom bar just switched to it
  if (v === "files") renderFiles(); else if (v === "brain") renderBrain(); else if (v === "playbook") renderPlaybook();
  else if (v === "tables") renderTables(); else if (v === "inbox") renderInbox(); else render();
}
function flash(el) {
  if (!el) return;
  const page = document.scrollingElement, top = page ? page.scrollTop : 0;
  el.scrollIntoView({ block: "center" });
  if (page) page.scrollTop = top;                   // scroll the panel it's in, never the page under the header
  el.classList.add("sflash"); setTimeout(() => el.classList.remove("sflash"), 1600);
}
function showRecord(title, body) {
  const m = $("#modal");
  m.innerHTML = `<div class="mbox wide"><h3>${esc(title)}</h3>${body}<div class="foot"><button type="button" class="btn" data-close>Close</button></div></div>`;
  m.classList.add("open");
}
function openHit(h) {
  if (!h) return;
  srClose();
  const inp = $("#searchBox"); if (inp) inp.blur();
  if (h.kind === "report" && window.wfReports) return window.wfReports.open(h);
  if (h.company_id && h.company_id !== UI.company) { UI.pendingHit = h; switchCompany(h.company_id); return; }
  const k = h.kind;
  if (k === "report") {
    const text = S.feed.find(f => f.id === h.id)?.text || h.snippet;
    return showRecord("Report", '<div class="box">' + linkPaths(text || "This report is no longer in the feed.") + '</div>');
  }
  if (k === "document") return window.wfDocuments?.open(h.id);
  if (k === "message") return window.wfChat?.open(h.id);
  if (k === "page") {
    if (/^[a-z_]+$/.test(h.id)) goView(h.id);
    return showRecord("Notification", `<div class="box">${esc(h.snippet)}</div>`);
  }
  if (k === "task") {
    UI.openTask = h.id; goView("tasks");
    setTimeout(() => flash(document.querySelector(`.tcard[data-task="${CSS.escape(h.id)}"]`)), 80);
  } else if (k === "file") {
    UI.filesPath = h.dir ? h.id : parentOf(h.id); UI.filePreview = h.dir ? null : h.id; UI.fileMode = null; goView("files");
  } else if (k === "artifact") {
    const a = h.artifact;
    if (!a || !a.exists) { toast(`${h.id} isn't there any more.`, "error"); return; }
    if (a.kind === "image") openLightbox([a.path], 0, [a]); else galPreview(a);
  } else if (k === "agent") {
    selectAgent(h.id);
  } else if (k === "directive") {
    openDirectiveTree(h.id);
  } else if (k === "question") {
    const q = S.questions[h.id];
    if (q && q.status === "open" && q.to_id === "human") { openQPanel(); return; }
    if (!q) { showRecord("Question", `<div class="box">${esc(h.snippet)}</div>`); return; }
    showRecord(`Question from ${nameOf(q.from_id)}`, `<div class="muted">${esc(q.status)} · ${ago(q.ts)} ago${q.to_id !== "human" ? " · to " + esc(nameOf(q.to_id)) : ""}</div>
      <div class="box">${esc(q.text)}</div>${threadHtml(q)}${q.answer ? `<div><b>Answer${q.answered_by ? " from " + esc(nameOf(q.answered_by)) : ""}</b></div><div class="box">${esc(q.answer)}</div>` : ""}
      ${q.withdraw_reason ? `<div class="hint">Withdrawn: ${esc(q.withdraw_reason)}</div>` : ""}`);
  } else if (k === "feed") {
    setFeedFilter("all");
    (UI.feedOpen || (UI.feedOpen = new Set())).add(h.id);
    $("#feed").dataset.k = "";
    if (isPhone()) { const b = document.querySelector(`[data-mview="feed"]`); if (b) b.click(); }
    render();
    const el = document.querySelector(`#feed [data-fi="${CSS.escape(h.id)}"]`);
    if (el) flash(el); else showRecord("Feed", `<div class="box">${esc(h.snippet)}</div>`);
  } else if (k === "brain") {
    goView("brain"); setTimeout(() => flash(document.querySelector(`[data-bf="${CSS.escape(h.id)}"]`)), 120);
  } else if (k === "lesson") {
    goView("playbook"); openLessonHistory(h.id);
  } else if (k === "row") {
    UI.tbl = h.table; UI.tblFilter = ""; UI.tblFlash = h.id; goView("tables");
  }
}
if ($("#searchBox")) {
  const inp = $("#searchBox");
  inp.addEventListener("input", () => { clearTimeout(SR.timer); srShow(); SR.timer = setTimeout(runSearch, 160); });
  inp.addEventListener("focus", () => { srShow(); renderSearch(); });
  inp.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (!SR.flat.length) return;
      SR.sel = (SR.sel + (e.key === "ArrowDown" ? 1 : -1) + SR.flat.length) % SR.flat.length;
      renderSearch();
      const on = $("#sresults .shit.on"); if (on) on.scrollIntoView({ block: "nearest" });
    } else if (e.key === "Enter") {
      e.preventDefault();
      clearTimeout(SR.timer);
      if (inp.value.trim() !== SR.q) runSearch(); else openHit(SR.flat[SR.sel]);
    } else if (e.key === "Escape") {
      e.preventDefault(); e.stopPropagation();
      if (inp.value) { inp.value = ""; runSearch(); } else { srClose(); inp.blur(); }
    }
  });
  $("#sresults").addEventListener("click", (e) => {
    if (e.target.closest("[data-sclose]")) { srClose(); return; }
    const b = e.target.closest("[data-shit]");
    if (b) openHit(SR.flat[+b.dataset.shit]);
  });
  $("#sresults").addEventListener("change", (e) => { if (e.target.id === "sAll") { SR.all = e.target.checked; runSearch(); } });
  $("#searchBtn").addEventListener("click", (e) => { e.stopPropagation(); document.body.classList.contains("searching") ? srClose() : srFocus(); });
  document.addEventListener("click", (e) => { if (!e.target.closest("#srch,#searchBtn")) srClose(); });
  document.addEventListener("keydown", (e) => {
    const t = e.target, typing = t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName));
    if (((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "k") || (e.key === "/" && !typing && !e.ctrlKey && !e.metaKey && !e.altKey)) {
      e.preventDefault(); srFocus();
    } else if (e.key === "Escape" && !$("#sresults").hidden) srClose();
  });
}

const moreViews = $("#moreViews");
document.addEventListener("click", (event) => {
  if (moreViews && !moreViews.contains(event.target)) moreViews.open = false;
});
moreViews?.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    moreViews.open = false;
    moreViews.querySelector("summary").focus();
  }
});
moreViews?.addEventListener("focusout", (event) => {
  if (event.relatedTarget && !moreViews.contains(event.relatedTarget)) moreViews.open = false;
});

// Keep one copy of each tab and card
// so links, checked answers and unsent notes survive switching modes.
const simpleTabs = ["inbox", "messages", "tasks", "reports", "gallery"];
let lastSimple = "inbox", restoreViewMode;
function updateViewBack(view) {
  if (simpleTabs.includes(view)) lastSimple = view;
  const back = $("#viewBack");
  back.hidden = !document.body.classList.contains("simple") || simpleTabs.includes(view) || (view === "feed" && isPhone());
  back.textContent = "Back to " + $('.tab[data-view="' + lastSimple + '"]').firstChild.textContent.trim();
}
function updateNeeds() {
  const items = [...(S.brain || []), ...(S.shared || [])].filter(c => c.status === "suggested");
  $("#reviewNeeds").hidden = !items.length;
  const dialog = $("#needsList");
  if (!dialog.open) return;
  if (!items.length) { dialog.close(); return; }
  $("#needsRows").replaceChildren(...items.map(item => {
    const fact = S.brain?.includes(item);
    const button = document.createElement("button");
    button.className = "btn";
    button.textContent = (fact ? "Shared fact · " : "Playbook · ") + item.text;
    button.onclick = () => {
      dialog.close();
      const view = fact ? "brain" : "playbook";
      goView(view);
      const business = UI.company;
      const locate = () => {
        if (business !== UI.company || UI.view !== view) return true;
        const el = $("#view-" + view).querySelector("[" + (fact ? "data-bf" : "data-shid") + '="' + CSS.escape(item.id) + '"]')?.closest(".bfact");
        if (!el) return false;
        el.tabIndex = -1;
        el.focus({ preventScroll: true });
        flash(el);
        return true;
      };
      // Playbook loads asynchronously.
      if (locate()) return;
      const observer = new MutationObserver(() => { if (locate()) { observer.disconnect(); clearTimeout(timer); } });
      observer.observe($("#view-" + view), { childList: true, subtree: true });
      const timer = setTimeout(() => {
        observer.disconnect();
        if (!locate()) toast("This suggestion is no longer available. Check the latest list.", "alert");
      }, 8000);
    };
    return button;
  }));
}
(() => {
  const galleryTab = $('.tab[data-view="gallery"]');
  const home = document.createComment("Outputs");
  galleryTab.before(home);
  function setMode(mode) {
    const simple = mode === "simple";
    document.body.classList.toggle("simple", simple);
    document.querySelectorAll(".viewMode [data-mode]").forEach(b => b.setAttribute("aria-pressed", b.dataset.mode === mode));
    if (simple) $("#moreViews").before(galleryTab);
    else home.after(galleryTab);
    $("#moreViews").open = false;
    const secondary = !simple && !!$("#moreViews .tab.on");
    $("#moreViews").classList.toggle("active", secondary);
    $("#moreLabel").textContent = secondary ? $("#moreViews .tab.on").firstChild.textContent : "More";
    updateViewBack(isPhone() ? document.body.dataset.mpane : UI.view);
  }
  let chosen = false, saving = Promise.resolve();
  setMode("advanced");
  restoreViewMode = () => {
    if (chosen || UI.initialMode === "advanced") return;
    setMode("simple");
    if (UI.view === "org" && !UI.sel && !location.hash && !location.search) goView("inbox");
  };
  $("#quickSettings").onclick = () => $("#viewSettings").showModal();
  $("#closeSettings").onclick = () => $("#viewSettings").close();
  document.querySelectorAll(".viewMode [data-mode]").forEach(b => b.onclick = () => {
    $("#viewSettings").close();
    chosen = true;
    const view = b.dataset.mode;
    setMode(view);
    saving = saving.then(() => post("/api/view", { view })).catch(() => {
      toast("View changed here but could not be saved. Select it again to retry.", "error");
    });
    if (!$("#viewBack").hidden) goView(lastSimple);
  });
  $("#viewBack").onclick = () => goView(lastSimple);
  $("#reviewNeeds").onclick = () => { $("#needsList").showModal(); updateNeeds(); };
  document.addEventListener("click", e => {
    const button = e.target.closest("[data-extra]");
    if (!button) return;
    const open = button.getAttribute("aria-expanded") !== "true";
    button.setAttribute("aria-expanded", open);
    button.textContent = open ? "Hide details" : "Show details";
    const full = button.closest(".ibq").querySelector(".ibmore");
    if (full) full.open = open;
  });
})();

openLast();
