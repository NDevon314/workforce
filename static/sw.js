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
