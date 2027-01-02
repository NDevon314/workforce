// Saves what you type while you type it, so a restart or an update doesn't lose it (drafts.py keeps it).
// A box takes part by having data-draft="some key". It's filled again when it comes back empty, and forgotten once it's
// emptied or sent. Radio buttons with the same key count as one box; "-" means none picked.
const Drafts = (() => {
  const saved = new Map(), early = new Set(), last = new WeakMap(), all = "[data-draft]";
  let dirty = new Map(), ready = false, timer = 0, busy = false;
  const isRadio = (el) => el.type === "radio";
  const same = (el) => [...document.querySelectorAll(all)].filter((x) => isRadio(x) && x.dataset.draft === el.dataset.draft);
  const read = (el) => isRadio(el) ? same(el).find((r) => r.checked)?.value ?? "-" : el.value;
  const mark = (el) => { const seen = { key: el.dataset.draft, v: read(el) }; (isRadio(el) ? same(el) : [el]).forEach((x) => last.set(x, seen)); };
  const known = (el) => { const seen = last.get(el); return seen && seen.key === el.dataset.draft ? seen : null; };
  function put(key, text) {
    if (!ready) early.add(key);                            // newer than what the first answer will bring, also when it's gone
    else if (text ? saved.get(key) === text : !saved.has(key)) return;
    if (text) saved.set(key, text); else saved.delete(key);
    dirty.set(key, text || null);
    timer = timer || setTimeout(flush, 250);
  }
  async function flush() {
    clearTimeout(timer); timer = 0;
    if (!dirty.size || busy) return;
    const going = dirty; dirty = new Map(); busy = true;
    const body = JSON.stringify({ set: Object.fromEntries(going) });
    try {
      const r = await fetch("/api/drafts", { method: "POST", headers: { "Content-Type": "application/json" }, body, keepalive: body.length < 30000 });
      if (!r.ok) throw new Error();
    } catch {                                            // the server is restarting: try again with what came in since
      dirty = new Map([...going, ...dirty]);
      timer = timer || setTimeout(flush, 2000);
    }
    busy = false;
    if (dirty.size && !timer) timer = setTimeout(flush, 250);
  }
  function fill(el) {                                    // a box seen for the first time
    const text = saved.get(el.dataset.draft);
    if (text !== undefined && (isRadio(el) || !el.value)) {
      if (isRadio(el)) {
        const rs = same(el), pick = rs.find((r) => r.value === text);
        if (pick) pick.checked = true; else if (text === "-") rs.forEach((r) => { r.checked = false; });
      } else el.value = text;
      mark(el);
      if (!isRadio(el)) el.dispatchEvent(new Event("input", { bubbles: true }));    // its height, its Send button
    } else mark(el);
  }
  // Looks at every box: new ones are filled, changed ones are saved. Run it before a redraw too: a box that was emptied
  // because its text was sent must be known as empty before its copy appears.
  function pass() {
    if (!ready) return;
    document.querySelectorAll(all).forEach((el) => {
      const seen = known(el);
      if (!seen) return fill(el);
      const v = read(el);
      if (v !== seen.v) { mark(el); put(el.dataset.draft, v); }
    });
  }
  // It was sent, or thrown away: what still stands in the box doesn't count any more.
  function clear(key) {
    document.querySelectorAll(all).forEach((el) => { if (el.dataset.draft === key) mark(el); });
    put(key, "");
  }
  const typed = (ev) => {
    const el = ev.target;
    if (!el.matches?.(all)) return;
    if (!known(el)) last.set(el, { key: el.dataset.draft, v: null });               // typed before its first look
    pass();
    if (!ready) put(el.dataset.draft, read(el));
  };
  document.addEventListener("input", typed);
  document.addEventListener("change", typed);
  document.addEventListener("click", () => setTimeout(pass, 0));
  window.addEventListener("pagehide", () => { pass(); flush(); });
  document.addEventListener("visibilitychange", () => { if (document.hidden) { pass(); flush(); } });
  setInterval(pass, 700);
  const after = [];
  (async function load() {
    try {
      const r = await fetch("/api/drafts", { cache: "no-store" });
      if (!r.ok) throw new Error();
      for (const [k, v] of Object.entries((await r.json()).drafts || {})) if (!early.has(k)) saved.set(k, v);
      ready = true;
      after.forEach((f) => f());
      pass();
    } catch { setTimeout(load, 3000); }
  })();
  return { pass, clear, put, get: (key) => saved.get(key), entries: () => [...saved], loaded: (f) => { if (ready) f(); else after.push(f); } };
})();
