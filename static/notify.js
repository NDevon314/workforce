// "🔔 Notify me": a system notification when an agent asks you something (and for alerts such as the budget).
// 1. While the dashboard tab or the installed app is open in the background, this page shows them itself.
// 2. If the PC has the push extra installed (pip install -e .[push]), this device also gets them when Workforce is
//    closed: it subscribes to Web Push and the service worker (sw.js) shows them. Then step 1 stays quiet here.
// Notifications need a secure address: https (Tailscale's https name) or localhost on the PC.
(() => {
  const PREF = "wf.notify", DEV = "wf.deviceId", ICON = "/static/icon-192.png";
  const N = { push: false, reason: "", known: null, company: undefined, lastAlert: 0 };
  const hasNotif = "Notification" in window;
  const perm = () => (hasNotif ? Notification.permission : "unsupported");
  const wanted = () => localStorage.getItem(PREF) === "1";
  const active = () => wanted() && perm() === "granted";
  const away = () => document.hidden || !document.hasFocus();
  const say = (t, kind) => (typeof toast === "function" ? toast(t, kind) : null);
  const cur = () => (typeof UI !== "undefined" ? UI : {});
  const who = (id) => (typeof nameOf === "function" ? nameOf(id) : id);
  const plain = (t) => String(t || "").replace(/^\s*#+\s*/gm, "").replace(/\*\*/g, "").replace(/\s+/g, " ").trim();
  const clip = (t, n) => (t.length > n ? t.slice(0, n - 1) + "…" : t);
  function deviceId() {
    let id = localStorage.getItem(DEV);
    if (!id) {
      id = crypto.randomUUID ? crypto.randomUUID() : Math.random().toString(36).slice(2) + Date.now().toString(36);
      localStorage.setItem(DEV, id);
    }
    return id;
  }
  const deviceLabel = () => (/iphone|ipad/i.test(navigator.userAgent) ? "iPhone/iPad" : /android/i.test(navigator.userAgent) ? "Android"
    : /windows/i.test(navigator.userAgent) ? "Windows" : /mac/i.test(navigator.userAgent) ? "Mac" : "Browser");
  const isIOS = /iphone|ipad|ipod/i.test(navigator.userAgent);

  function why() {
    if (!window.isSecureContext)
      return "Notifications need a secure address. On your phone, open Workforce's https address from Tailscale "
        + "(run tailscale serve --bg 8765 on the PC), not the http:// one. See docs/phone.md.";
    if (!hasNotif)
      return isIOS ? "On iPhone, add Workforce to the Home Screen first (Share → Add to Home Screen), open it from there, then tap Notify me."
        : "This browser can't show notifications.";
    if (perm() === "denied") return "Notifications are blocked for this site. Allow them in the browser's site settings, then tap Notify me again.";
    if (active()) return N.push ? "On. This device gets new questions and alerts even when Workforce is closed."
      : "On while Workforce is open here, even in the background. " + (N.reason || "");
    return "Get a notification when an agent asks you something, with one-tap answers.";
  }
  function paint() {
    const on = active(), text = why();
    document.querySelectorAll("[data-notify]").forEach((b) => {
      b.hidden = false;
      b.classList.toggle("on", on);
      b.textContent = on ? (b.id === "notifyBtn" ? "🔔 On" : "🔔 Notifications on (tap to turn off)") : "🔔 Notify me";
      b.title = text;
    });
    const hint = document.getElementById("notifyHint");
    if (hint) {
      hint.hidden = false;
      hint.textContent = text + " ";
      if (on) { const t = document.createElement("button"); t.className = "linkbtn"; t.dataset.notifytest = "1"; t.textContent = "Send a test"; hint.appendChild(t); }
    }
  }

  async function swReg() {
    if (!("serviceWorker" in navigator) || !window.isSecureContext) return null;
    try {
      await navigator.serviceWorker.register("/sw.js");
      return await Promise.race([navigator.serviceWorker.ready, new Promise((r) => setTimeout(() => r(null), 5000))]);
    } catch { return null; }
  }
  const getReg = async () => ("serviceWorker" in navigator ? (await navigator.serviceWorker.getRegistration().catch(() => null)) || null : null);
  function b64u(s) {
    const b = atob((s + "===".slice((s.length + 3) % 4)).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(b, (c) => c.charCodeAt(0));
  }
  function sameKey(buf, key) {
    const a = new Uint8Array(buf);
    return a.length === key.length && a.every((x, i) => x === key[i]);
  }
  const postJSON = (url, body) => fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });

  // Real push (works with the app closed), when the PC supports it.
  async function syncPush(reg) {
    N.push = false; N.reason = "";
    if (!reg || !reg.pushManager) { N.reason = "This browser can't receive push here, so close-the-app notifications are off."; return; }
    let st;
    try {
      const r = await fetch("/api/push/status?device_id=" + encodeURIComponent(deviceId()));
      if (!r.ok) return;
      st = await r.json();
    } catch { return; }
    if (!st.available) { N.reason = st.reason || ""; return; }
    try {
      const key = b64u(st.public_key);
      let sub = await reg.pushManager.getSubscription();
      if (sub && sub.options && sub.options.applicationServerKey && !sameKey(sub.options.applicationServerKey, key)) { await sub.unsubscribe(); sub = null; }
      if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
      const r = await postJSON("/api/push/subscribe", { device_id: deviceId(), subscription: sub.toJSON(), label: deviceLabel() });
      const j = await r.json().catch(() => ({}));
      N.push = !!(r.ok && j.ok);
      if (!N.push) N.reason = j.reason || j.detail || "";
    } catch (e) {
      N.reason = "This browser refused push (" + ((e && e.message) || e) + "), so notifications show only while Workforce is open.";
    }
  }

  async function turnOn() {
    if (!window.isSecureContext || !hasNotif) { say(why(), "error"); paint(); return; }
    let p = perm();
    if (p === "default") p = await Notification.requestPermission();
    if (p !== "granted") { say(why(), "error"); paint(); return; }
    localStorage.setItem(PREF, "1");
    await syncPush(await swReg());
    paint();
    say(N.push ? "Notifications on. You'll hear about new questions even when Workforce is closed."
      : "Notifications on while Workforce is open here, even in the background. " + N.reason, "report");
  }
  async function turnOff() {
    localStorage.setItem(PREF, "");
    try {
      const reg = await getReg(), sub = reg && reg.pushManager ? await reg.pushManager.getSubscription() : null;
      await postJSON("/api/push/unsubscribe", { device_id: deviceId(), endpoint: sub ? sub.endpoint : "" });
      if (sub) await sub.unsubscribe();
    } catch {}
    N.push = false;
    paint();
    say("Notifications off on this device.", "report");
  }

  async function show(title, opts) {
    if (!active()) return;
    opts = { requireInteraction: true, ...opts };     // on a computer it stays until you click or close it
    try {
      const reg = await getReg();
      if (reg) { await reg.showNotification(title, { icon: ICON, badge: ICON, renotify: false, ...opts }); return; }
      const { actions, ...rest } = opts;   // plain notifications (no service worker) can't have buttons
      const n = new Notification(title, { icon: ICON, ...rest });
      n.onclick = () => { window.focus(); openFrom({ company: (rest.data || {}).company, report: rest.data?.report, chat: (rest.data || {}).chat, questions: (rest.data || {}).kind === "question" }); n.close(); };
    } catch {}
  }
  async function closeTag(tag) {
    try { const reg = await getReg(); if (reg) (await reg.getNotifications({ tag })).forEach((n) => n.close()); } catch {}
  }

  function onEvent(ev) {
    const d = ev.data || {}, ui = cur(), company = (ui.companyMeta && ui.companyMeta.name) || "Workforce";
    if (ev.type === "request_done") {
      if (N.push || !document.hidden || questionsHeld()) return;
      show(company + ": " + d.request, {body: d.answer, tag: "wf-report-" + ui.company + "-" + d.id,
        data: {kind: "report", company: ui.company, report: d.report}});
      return;
    }
    if (ev.type === "question") {
      if (d.to_id !== "human") return;
      const tag = `wf-q-${ui.company || ""}-${d.id}`;
      if (d.status !== "open") { closeTag(tag); return; }   // answered here, on another device, or withdrawn
      if (N.known) { if (N.known.has(d.id)) return; N.known.add(d.id); }
      if (N.push || !away() || (typeof questionsHeld === "function" && questionsHeld())) return;
      const answers = (typeof quickReplies === "function" ? quickReplies(d) : []).slice(0, Math.min(2, Notification.maxActions || 2));
      show(clip(`${who(d.from_id)} asks · ${company}`, 80), {
        body: clip(plain(d.text), 240), tag,
        data: { kind: "question", company: ui.company || null, qid: d.id, answers: answers.map((o) => o.send) },
        actions: answers.map((o, i) => /<your [^>]+>|: type your /i.test(o.send)
          ? { action: "open" + i, title: "Open to reply" }
          : { action: "a" + i, title: clip(o.text, 40) }),
      });
    } else if (ev.type === "chat_unread") {        // an answer in Messages that nobody has on screen
      if (N.push || !away()) return;
      show(clip(`${d.name} · ${company}`, 80), { body: clip(plain(d.text), 240), tag: `wf-m-${ui.company || ""}-${d.agent_id}`,
        data: { kind: "message", company: ui.company || null, chat: d.agent_id } });
    } else if (ev.type === "feed" && d.kind === "alert") {
      if (N.push || !away()) return;
      const text = String(d.text || ""), budget = /budget/i.test(text);
      if (!budget && Date.now() - N.lastAlert < 120000) return;   // a noisy minute buzzes once
      N.lastAlert = Date.now();
      show(`${company}: ${budget ? "budget" : "alert"}`, { body: clip(plain(text), 240), tag: `wf-alert-${ui.company || ""}`,
        data: { kind: "alert", company: ui.company || null } });
    } else if (ev.type === "feed" && d.kind === "briefing") {
      if (N.push || !away()) return;
      show(`${company}: briefing`, { body: clip(String(d.text || "").replace(/\*\*/g, ""), 400), tag: `wf-brief-${ui.company || ""}`,
        data: { kind: "briefing", company: ui.company || null } });
    }
  }
  // A fresh snapshot (first load, reconnect, business switch): questions already waiting are known, not new. After a
  // reconnect on the same business, ones that arrived while the connection was down still get a notification.
  function onSnapshot(d) {
    if (N.pendingReport) {
      const pending = N.pendingReport;
      N.pendingReport = null;
      setTimeout(() => openFrom(pending), 0);
    }
    const cid = d.company ? d.company.id : null, qs = d.questions || [];
    if (N.known && N.company === cid)
      qs.filter((q) => q.status === "open" && q.to_id === "human" && !N.known.has(q.id)).forEach((q) => onEvent({ type: "question", data: q }));
    N.company = cid;
    N.known = new Set(qs.map((q) => q.id));
  }
  function openFrom(m) {
    const ui = cur();
    if (m.report) {
      if (!ui.ready) { N.pendingReport = m; return; }
      return openHit({kind:"report", id:m.report, company_id:m.company});
    }
    if (m.company && ui.company !== undefined && m.company !== ui.company && typeof switchCompany === "function") switchCompany(m.company);
    if (m.chat && window.wfChat) window.wfChat.open(m.chat);
    if (m.questions && document.getElementById("qpanel") && typeof openQPanel === "function") openQPanel();
  }
  window.wfNotify = { event: onEvent, snapshot: onSnapshot };

  document.addEventListener("click", (e) => {
    if (e.target.closest("[data-notifytest]")) {
      e.preventDefault();
      if (N.push) postJSON("/api/push/test", { device_id: deviceId() }).then((r) => r.json()).then((j) => say(j.ok ? "Test sent. It should arrive in a few seconds." : "The test didn't go through. " + (j.reason || ""), j.ok ? "report" : "error")).catch(() => {});
      else show("Workforce", { body: "Test notification: notifications work here.", tag: "wf-test", data: { kind: "test" } });
      return;
    }
    if (!e.target.closest("[data-notify]")) return;
    e.preventDefault();
    active() ? turnOff() : turnOn();
  });
  if ("serviceWorker" in navigator)
    navigator.serviceWorker.addEventListener("message", (e) => {
      if (e.data?.type === "wf-visible") {
        e.ports[0]?.postMessage(!document.hidden && cur().company === e.data.company);
        return;
      }
      if (e.data && e.data.type === "wf-open") { window.focus(); openFrom(e.data); } });

  // Opened from a notification: /?openq=1&company=<id>
  const qp = new URLSearchParams(location.search);
  if (qp.has("openq") || qp.has("company") || qp.has("chat") || qp.has("report")) {
    history.replaceState(history.state, "", location.pathname);
    openFrom({ company: qp.get("company"), chat: qp.get("chat"), report: qp.get("report"), questions: qp.has("openq") });
  }

  paint();
  if (active()) swReg().then(syncPush).then(paint);
})();
