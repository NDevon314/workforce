// Workforce service worker: lets the dashboard be installed as an app. It never caches live data (/api, /ws),
// and always tries the network first, so updates show up straight away; cached pages are only an offline fallback.
const CACHE = "workforce-shell-v1";
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  if (url.pathname.startsWith("/api/") || url.pathname === "/ws") return;
  e.respondWith(fetch(e.request).then((resp) => {
    if (resp.ok && !resp.redirected && (url.pathname === "/" || url.pathname.startsWith("/static/"))) {
      const copy = resp.clone();
      caches.open(CACHE).then((c) => c.put(e.request, copy));
    }
    return resp;
  }).catch(() => caches.match(e.request)));
});

// ---------------------------------------------------------------- notifications
// A choice requiring typed text must open the card, including on older notifications.
const needsReplyText = (answer) => /<your [^>]+>|: type your /i.test(answer || "");
function notificationActions(payload) {
  return (payload.actions || []).map((button) => {
    const match = /^a(\d)$/.exec(button.action);
    return match && needsReplyText(payload.data?.answers?.[+match[1]])
      ? { action: "open" + match[1], title: "Open to reply" } : button;
  });
}
// Pushed by Workforce (push.py) when the app is closed: a new question for you, or an alert.
self.addEventListener("push", (e) => {
  let p = {};
  try { p = e.data ? e.data.json() : {}; } catch { p = { body: e.data ? e.data.text() : "" }; }
  e.waitUntil((async () => {
    if (p.data?.kind === "report") {
      const tabs = await self.clients.matchAll({type:"window", includeUncontrolled:true});
      const visible = await Promise.all(tabs.filter(t => t.visibilityState === "visible").map(t =>
        new Promise(resolve => {
          const channel = new MessageChannel();
          const done = value => { channel.port1.close(); resolve(value); };
          const timer = setTimeout(() => done(false), 600);
          channel.port1.onmessage = e => { clearTimeout(timer); done(e.data); };
          t.postMessage({type:"wf-visible", company:p.data.company}, [channel.port2]);
        })));
      if (visible.some(Boolean)) return;
    }
    return self.registration.showNotification(p.title || "Workforce", {
    body: p.body || "", tag: p.tag || "wf", data: p.data || {}, actions: notificationActions(p),
    icon: "/static/icon-192.png", badge: "/static/icon-192.png", renotify: false,
    requireInteraction: true,      // on a computer it stays until you click or close it
    });
  })());
});

// A tap on an answer button answers the question right there; a tap on the notification opens the questions panel.
self.addEventListener("notificationclick", (e) => {
  const n = e.notification, d = n.data || {};
  n.close();
  const m = /^a(\d)$/.exec(e.action || "");
  if (m && d.qid && d.answers && d.answers[+m[1]] && !needsReplyText(d.answers[+m[1]])) {
    const failed = (why) => self.registration.showNotification("Couldn't answer", {
      body: why + " Open Workforce to answer.", tag: n.tag, data: { ...d, answers: null }, icon: "/static/icon-192.png" });
    e.waitUntil(fetch(`/api/questions/${encodeURIComponent(d.qid)}/answer`, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(d.company ? { "X-Company": d.company } : {}) },
      body: JSON.stringify({ answer: d.answers[+m[1]] }),
    }).then(async (r) => {
      if (!r.ok) { const j = await r.json().catch(() => ({})); return failed(String(j.detail || r.statusText || "Error") + "."); }
    }).catch(() => failed("Workforce couldn't be reached.")));
    return;
  }
  const wantQ = d.kind === "question";
  const url = "/?" + (d.report ? "report=" + encodeURIComponent(d.report) + "&" : "") + (wantQ ? "openq=1&" : "") + (d.chat ? "chat=" + encodeURIComponent(d.chat) + "&" : "") + (d.company ? "company=" + encodeURIComponent(d.company) : "");
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((list) => {
    const c = list.find((w) => new URL(w.url).origin === self.location.origin);
    if (c) { c.postMessage({ type: "wf-open", report: d.report || null, company: d.company || null, chat: d.chat || null, questions: wantQ }); return c.focus(); }
    return self.clients.openWindow(url);
  }));
});
