// Messages: talk back and forth with anyone on staff (chat.py). Loaded after app.js and uses its helpers.
// The page is drawn once and then only added to: a live update never moves what you're reading, and never touches the
// text box. New messages are followed only when you're already at the bottom.
(() => {
  const view = $("#view-messages");
  if (!view) return;
  const C = { biz: null, people: {}, open: null, want: null, drafts: {}, sending: new Set(), loaded: false, pinned: true, missed: false, texts: new Map() };
  view.innerHTML = `<div class="msgs">
    <div class="mlist" role="list" aria-label="Staff"></div>
    <section class="mconv" hidden>
      <header><button class="btn small mback" data-mback aria-label="Back to the list">‹ Back</button><b class="mname"></b><span class="mrole"></span>
        <button class="btn small" data-mprofile>Profile</button></header>
      <div class="mbody" tabindex="0" aria-label="Conversation"></div>
      <button class="btn small mnew" hidden>↓ New messages</button>
      <div class="mstate" role="status" aria-live="polite"></div>
      <form><textarea rows="1" maxlength="4000" aria-label="Message"></textarea><button class="btn primary">Send</button></form>
    </section>
    <div class="mnone empty">Pick someone to write to.<br>Questions get an answer here. Work you ask for goes on their list, and you'll see a line saying so.</div></div>`;
  const root = $(".msgs", view), list = $(".mlist", view), conv = $(".mconv", view), body = $(".mbody", view), box = $("textarea", view),
    stateEl = $(".mstate", view), more = $(".mnew", view);
  const key = (id) => `${C.biz}/${id}`;
  const current = (id, biz) => C.open === id && C.biz === biz && UI.company === biz;
  const showing = () => UI.view === "messages" && !view.hidden && view.offsetParent !== null;
  const covered = () => !$("#qpanel").hidden || (isPhone() && $("#drawer").classList.contains("open"));      // the questions, or a profile on a phone
  const onScreen = (id) => C.open === id && C.loaded && showing() && !covered() && !document.hidden && document.hasFocus();
  // While another tab is open nothing here has a size, so what counts is where it was left (pinned: at the bottom).
  const atBottom = () => (showing() ? body.scrollHeight - body.scrollTop - body.clientHeight <= 4 : C.pinned);
  const toBottom = () => { C.pinned = true; if (!showing()) { C.missed = true; return; } body.scrollTop = body.scrollHeight; more.hidden = true; };
  function catchUp() {                             // back on this tab: follow what came in meanwhile, or say it's there
    if (!showing()) return;
    if (C.pendingDivider) {
      positionDivider(C.pendingDivider);
      return;
    }
    if (!C.missed) return;
    C.missed = false;
    if (C.pinned) toBottom(); else showMore();
  }
  function showMore() {
    const n = C.people[C.open]?.unread;
    more.textContent = n ? n + (n === 1 ? " new message " : " new messages ") + "\u2193" : "New messages \u2193";
    more.hidden = false;
  }
  function firstUnread(msgs, p) {
    if (!p.unread) return;
    const first = msgs.find(m => m.by === "agent" && m.ts > (p.read || 0));
    const row = first && body.querySelector(`[data-mid="${CSS.escape(first.id)}"]`);
    if (!row) return;
    const line = document.createElement("div");
    line.className = "mfirst"; line.textContent = "First unread";
    body.insertBefore(line, row);
    if (!showing()) { C.pendingDivider = line; return; }
    positionDivider(line);
  }
  function positionDivider(line) {
    C.pendingDivider = null;
    C.missed = false;
    body.scrollTop += line.getBoundingClientRect().top - body.getBoundingClientRect().top - 8;
    C.pinned = atBottom();
    if (!C.pinned) showMore();
  }
  const when = (ts) => { const d = new Date(ts * 1000), t = clock(ts).slice(0, 5); return d.toDateString() === new Date().toDateString() ? t : d.toLocaleDateString([], { month: "short", day: "numeric" }) + " " + t; };

  function badge() {
    const n = Object.values(C.people).reduce((s, p) => s + (p.unread || 0), 0);
    ["#msgN", "#mMsg"].forEach((s) => { const b = $(s); if (b) { b.hidden = !n; b.textContent = n > 9 ? "9+" : n; } });
  }
  function drawList() {
    badge();
    const ids = new Set([...Object.values(S.agents).filter(alive).map((a) => a.id), ...Object.keys(C.people).filter((i) => C.people[i].last)]);
    const rank = (a) => (a.role_tag === "comms" ? 0 : a.kind === "leader" ? 1 : 2);
    const html = [...ids].map((i) => S.agents[i]).filter(Boolean)
      .sort((a, b) => ((C.people[b.id] || {}).last || { ts: 0 }).ts - ((C.people[a.id] || {}).last || { ts: 0 }).ts || rank(a) - rank(b) || a.hired_ts - b.hired_ts)
      .map((a) => {
        const p = C.people[a.id] || {}, l = p.last;
        const line = p.typing ? "typing…" : l ? (l.by === "boss" ? "You: " : "") + l.text : titled(a) ? (a.kind === "leader" ? "Leader" : "Worker") : a.title;
        return `<button role="listitem" class="mp${a.id === C.open ? " on" : ""}${p.unread ? " new" : ""}${alive(a) ? "" : " gone"}" data-mp="${esc(a.id)}">
          <span class="dot s-${esc(a.status)}"></span><span class="mpn">${esc(a.name)}${alive(a) ? "" : " (left)"}</span><span class="mpt">${l ? when(l.ts) : ""}</span>
          <span class="mpl">${esc(line)}</span>${p.unread ? `<span class="nb" aria-label="${p.unread} unread">${p.unread}</span>` : ""}</button>`;
      }).join("");
    if (list.dataset.h === html) return;
    const top = list.scrollTop, at = document.activeElement && document.activeElement.dataset && document.activeElement.dataset.mp;
    list.innerHTML = html; list.dataset.h = html; list.scrollTop = top;
    if (at) { const b = list.querySelector(`[data-mp="${CSS.escape(at)}"]`); if (b) b.focus({ preventScroll: true }); }
  }
  function questionLink(id) {
    const q = S.questions[id];
    if (!q) return "";
    if (q.status === "open" && q.to_id === "human" && questionsHeld()) return "Waiting until you resume";
    return q.status === "open" ? `<button type="button" class="linkbtn" data-mquestion="${esc(id)}">Open the question</button>`
      : q.status === "answered" ? "Answered" : "Closed";
  }
  const bubble = (m) => `<div class="mt${m.by === "agent" ? " md" : ""}">${m.by === "agent" ? md(m.text) : esc(m.text)}</div>
    <div class="mm">${when(m.ts)} · <button class="linkbtn" data-mcopy="${esc(m.id)}">Copy</button>${m.by === "agent" && m.question_id ? ` <span data-mstatus="${esc(m.question_id)}">${questionLink(m.question_id)}</span>` : ""}${m.by === "boss" && !m.handed && !m.source && alive(S.agents[C.open]) ? ` · <button class="linkbtn" data-mwork="${esc(m.id)}" title="Put this on their list. If you are answering their question, your earlier request goes with it.">Give as work</button>` : ""}</div>`;
  // Add or update messages in place. Nothing already on the page is redrawn unless it changed.
  // all: msgs is the whole conversation, so what's on the page but not in it came in after it was fetched.
  function put(msgs, jump, all) {
    const follow = jump || atBottom();
    const find = (id) => body.querySelector(`[data-mid="${CSS.escape(id)}"]`), ids = all && new Set(msgs.map((m) => m.id));
    let added = false, before = null;
    if (all) { const kids = [...body.children]; before = kids[kids.map((x) => ids.has(x.dataset.mid)).lastIndexOf(true) + 1] || null; }   // older ones the server no longer keeps stay at the top
    const places = new Map();                      // the server's order, never the clock's: each goes before the next one that's there
    if (all) [...msgs].reverse().forEach((m) => { places.set(m.id, before); before = find(m.id) || before; });
    msgs.forEach((m) => {
      C.texts.set(m.id, m.text);
      let el = find(m.id);
      if (!el) { el = document.createElement("div"); el.dataset.mid = m.id; el.className = "ms " + m.by; added = true;
        body.insertBefore(el, places.get(m.id) || null); }
      const html = bubble(m);
      if (el.dataset.h !== html && !selecting(el)) { el.innerHTML = html; el.dataset.h = html; }
    });
    if (follow) toBottom(); else if (added) { if (showing()) showMore(); else C.missed = true; }
  }
  function drawState() {
    const p = C.people[C.open] || {}, a = S.agents[C.open];
    if (!a) return;
    const follow = atBottom(), html = C.loadError
      ? `Couldn't load messages. <button type="button" class="btn small" data-mretry${C.retrying ? " disabled" : ""}>Retry</button>`
      : p.note ? esc(p.note) : p.typing ? `<span class="mtyping"><i></i><i></i><i></i></span> ${esc(a.name)} is typing…` : "";
    if (stateEl.dataset.h !== html) { stateEl.innerHTML = html; stateEl.dataset.h = html; }
    const can = p.can_send !== false && alive(a);
    const button = $("form button", conv), sending = C.sending.has(key(C.open));
    box.disabled = !can;
    button.disabled = !can || sending;
    button.textContent = sending ? "Sending\u2026" : "Send";
    const ph = can ? `Message ${a.name}` : "You can't write here any more";
    if (box.placeholder !== ph) box.placeholder = ph;
    if (follow) toBottom();
  }
  function read(id) {
    const p = C.people[id];
    // A reconnect can deliver the summary before the actual messages.
    if (!p?.unread || !C.texts.has(p.last?.id) || C.pendingDivider || !onScreen(id) || !atBottom() || !current(id, C.biz)) return;
    const ts = p.last?.ts || 0, biz = C.biz, previous = p.unread;
    const oldRead = p.read;
    p.read = ts; p.unread = 0; drawList();
    post(`/api/chats/${encodeURIComponent(id)}/read`, { ts }, biz).catch(() => {
      if (C.biz === biz && C.people[id] === p) { p.read = oldRead; p.unread = previous; drawList(); }
    });
  }
  // Keep live messages and read receipts that arrived while a request was in flight.
  const newer = (p, d) => p?.last?.ts > (d?.last?.ts || 0) || p?.read > (d?.read || 0);
  async function load(id) {
    const biz = C.biz, ticket = C.ticket = {};
    let d;
    try { d = await api("GET", `/api/chats/${encodeURIComponent(id)}`, undefined, biz); }
    catch {
      if (current(id, biz) && C.ticket === ticket) { C.retrying = false; C.loadError = true; drawState(); }
      return;
    }
    if (!current(id, biz) || C.ticket !== ticket) return;
    C.retrying = C.loadError = false;
    const existing = C.people[id];
    if (!newer(existing, d)) {
      C.people[id] = { ...existing, ...d, msgs: undefined };
    }
    put(d.msgs, !C.loaded, true);
    drawState(); drawList();
    if (!C.loaded) firstUnread(d.msgs, C.people[id]);
    C.loaded = true; read(id);
  }
  function keepDraft() { if (C.open) C.drafts[key(C.open)] = box.value; }
  function grow() {
    const follow = atBottom();
    box.style.height = "auto";
    box.style.height = Math.min(box.scrollHeight + 2, 160) + "px";
    if (follow) toBottom();
  }
  function leave() { keepDraft(); C.open = null; conv.hidden = true; root.classList.remove("open"); $(".mnone", view).hidden = false; drawList(); }
  function open(id) {
    const a = S.agents[id];
    if (!a) { C.want = id; return; }       // another business's conversation: opened when its data arrives
    C.want = null;
    UI.sel = null;                          // the staff window closes
    if (!$("#qpanel").hidden) { if (history.state && history.state.qpanel) history.replaceState(null, ""); closeQPanel(true); }
    if (C.open !== id) {                    // before the tab shows, or the one left open there would count as read
      keepDraft(); C.pendingDivider = null; C.pinned = true; C.missed = C.loaded = C.retrying = C.loadError = false; C.texts.clear();
      C.open = id; C.still = ["paused", "fired"].includes(a.status) ? a.status : ""; body.innerHTML = ""; more.hidden = true; stateEl.innerHTML = stateEl.dataset.h = "";
      box.value = C.drafts[key(id)] || ""; box.dataset.draft = "chat|" + key(id); Drafts.pass();
    }
    if (!showing()) goView("messages");
    render();
    conv.hidden = false; root.classList.add("open"); $(".mnone", view).hidden = true;
    $(".mname", conv).textContent = a.name;
    $(".mrole", conv).textContent = titled(a) ? "" : a.title;
    drawState(); drawList(); grow(); load(id);
    if (!isPhone() && !box.disabled) box.focus();
  }
  async function send() {
    const id = C.open, biz = C.biz, k = key(id), text = box.value.trim();
    if (!id || !current(id, biz) || box.disabled || !text || C.sending.has(k)) return;
    toBottom();
    C.sending.add(k); drawState();
    try {
      const m = await post(`/api/chats/${encodeURIComponent(id)}`, { text }, biz);
      if (current(id, biz)) {
        if (box.value.trim() === text) { box.value = ""; Drafts.clear("chat|" + k); grow(); }
        put([m]);   // The owner may have scrolled up while the send was pending.
      } else if ((C.drafts[k] || "").trim() === text) { C.drafts[k] = ""; Drafts.clear("chat|" + k); }
    } catch {} // api() said why. Keep the draft.
    finally { C.sending.delete(k); if (current(id, biz)) drawState(); }
  }
  async function snapshot() {                      // first load, a reconnect, a pause, or another business
    if (C.biz !== UI.company) { if (C.open) leave(); C.biz = UI.company; C.people = {}; }
    const biz = C.biz, request = C.snapshot = {};
    let d;
    try { d = await api("GET", "/api/chats"); } catch { return; }
    if (C.biz !== biz || UI.company !== biz || request !== C.snapshot) return;
    const people = Object.fromEntries(d.chats.map((p) => [p.agent_id, p]));
    for (const [id, p] of Object.entries(C.people)) {
      if (newer(p, people[id])) people[id] = p;
    }
    C.people = people;
    drawList();
    if (C.want) open(C.want); else if (C.open) load(C.open);
  }
  function event(ev) {
    const d = ev.data || {};
    if (ev.type === "companies") {
      body.querySelectorAll("[data-mstatus]").forEach(el => { el.innerHTML = questionLink(el.dataset.mstatus); });
      return;
    }
    if (ev.type === "question") {
      body.querySelectorAll(`[data-mstatus="${CSS.escape(d.id)}"]`).forEach(el => { el.innerHTML = questionLink(d.id); });
      return;
    }
    if (ev.type === "agent") {
      const still = d.status === "paused" || d.status === "fired" ? d.status : "";
      if (d.id === C.open && C.still !== still) { C.still = still; load(d.id); }    // paused, resumed or fired: the line under the chat
      clearTimeout(C.t); C.t = setTimeout(() => { if (showing()) { drawList(); if (C.open) drawState(); } }, 250); return;
    }
    if (ev.type === "chat_unread") { if (!onScreen(d.agent_id)) toast(`${d.name}: ${popText(d.text)}`, "report"); return; }
    if (ev.type !== "chat") return;
    const { msgs, ...p } = d;
    C.people[d.agent_id] = p;
    if (C.open === d.agent_id) { put(msgs || []); drawState(); }
    drawList(); read(d.agent_id);
  }
  window.wfChat = { open, event, snapshot, show: () => { drawList(); if (C.open) { drawState(); catchUp(); read(C.open); } } };

  view.addEventListener("click", (e) => {
    if (e.target.closest("[data-mretry]")) { e.stopPropagation(); C.retrying = true; drawState(); load(C.open); return; }
    const q = e.target.closest("[data-mquestion]");
    if (q) {
      e.stopPropagation();
      openQPanel();
      const card = document.querySelector(`#qpList [data-qid="${CSS.escape(q.dataset.mquestion)}"]`);
      if (card) { card.tabIndex = -1; card.focus({ preventScroll: true }); card.scrollIntoView({ block: "start" }); }
      return;
    }
    const c = e.target.closest("[data-mcopy]");
    if (c) {
      e.stopPropagation();
      copyText(C.texts.get(c.dataset.mcopy) || "").then((ok) => { c.textContent = ok ? "Copied" : "Couldn't copy"; setTimeout(() => { c.textContent = "Copy"; }, 2000); });
      return;
    }
    const p = e.target.closest("[data-mp]"), w = e.target.closest("[data-mwork]");
    if (p) { e.stopPropagation(); open(p.dataset.mp); }
    else if (w) { e.stopPropagation(); w.disabled = true; post(`/api/chats/${encodeURIComponent(C.open)}/work`, { message_id: w.dataset.mwork }, C.biz).catch(() => { w.disabled = false; }); }
    else if (e.target.closest("[data-mback]")) { e.stopPropagation(); leave(); }
    else if (e.target.closest("[data-mprofile]")) { e.stopPropagation(); selectAgent(C.open); }
    else if (e.target.closest(".mnew")) { toBottom(); read(C.open); }
  });
  body.addEventListener("scroll", () => { if (!showing()) return; C.pinned = atBottom(); if (C.pinned) { more.hidden = true; read(C.open); } });
  box.addEventListener("input", grow);
  box.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); } });
  $("form", conv).addEventListener("submit", (e) => { e.preventDefault(); send(); });
  const back = () => { if (C.open) read(C.open); };
  window.addEventListener("focus", back);
  document.addEventListener("visibilitychange", back);
  const uncovered = new MutationObserver(() => setTimeout(back));     // what covered the conversation closed
  uncovered.observe($("#qpanel"), { attributes: true, attributeFilter: ["hidden"] });
  uncovered.observe($("#drawer"), { attributes: true, attributeFilter: ["class"] });
  if (UI.ready) snapshot();                        // the data came before this script did
})();
