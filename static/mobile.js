// Phone layout for the Workforce dashboard: a bottom bar switches between the org chart, tasks, files,
// the "Updates" panel (directive box, questions, feed) and "More". Wider screens ignore all of this.
(() => {
  const body = document.body;
  const nav = document.getElementById("mnav");
  if (!nav) return;
  const status = document.getElementById("phoneStatus");
  status.onclick = () => {
    const open = body.classList.toggle("statusOpen");
    status.setAttribute("aria-expanded", String(open));
    status.textContent = open ? "Hide status" : "Status";
  };
  const VIEWS = ["org", "tasks", "messages", "inbox", "reports", "documents", "files", "gallery", "insights", "brain", "goals", "evals", "tables", "playbook", "import", "audit"];

  function closeDrawer() {
    const lh = document.getElementById("lhist");   // a lesson's history (Playbook): closes when you switch panes
    if (lh && lh.classList.contains("open") && typeof closeLessonHistory === "function") closeLessonHistory();
    const dr = document.getElementById("drawer");
    if (dr && dr.classList.contains("open")) document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
  }

  function markPane(p) {
    body.dataset.mpane = p;
    updateViewBack(p);
    const buttons = nav.querySelectorAll("[data-mview]");
    const current = Array.from(buttons).find(b => b.dataset.mview === p && (!body.classList.contains("simple") || !["reports","gallery","feed"].includes(p)))
      || nav.querySelector('[data-mview="more"]');
    buttons.forEach((b) => {
      b.classList.toggle("on", b === current);
      if (b === current) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    });
  }

  function setPane(p) {
    markPane(p);
    if (VIEWS.includes(p)) {
      const tab = document.querySelector(`.tab[data-view="${p}"]`);
      if (tab && !tab.classList.contains("on")) tab.click();
      else if (p === "inbox") renderInbox();
      else if (p === "messages" && window.wfChat) window.wfChat.show();      // back from Updates: what's on screen is read now
    }
    closeDrawer();
    const view = document.getElementById(VIEWS.includes(p) ? "view-" + p : p === "feed" ? "feed" : "mmore");
    if (view) view.scrollTop = 0;
  }

  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-mview]");
    if (!b) return;
    e.preventDefault();
    const fromMore = b.closest("#mmore");
    setPane(b.dataset.mview);
    if (!window.matchMedia("(max-width: 760px)").matches) return;
    if (b.dataset.mview === "more") {
      [...document.querySelectorAll("#mmore [data-mview]")].find(el => el.offsetWidth)?.focus();
    } else if (fromMore) {
      const view = document.getElementById("view-" + b.dataset.mview);
      if (view) {
        view.tabIndex = -1;
        view.focus({ preventScroll: true });
      }
    }
  });
  // Keep the bottom bar in step when a desktop tab is used (e.g. a link elsewhere switches views).
  document.addEventListener("click", (e) => {
    const t = e.target.closest(".tab[data-view]");
    if (t && body.dataset.mpane !== t.dataset.view && VIEWS.includes(t.dataset.view))
      markPane(t.dataset.view);
  });
  // notify.js runs next and opens the requested conversation or question panel.
  setPane(window.matchMedia("(max-width: 760px)").matches ? "feed" : "org");

  // Signed in from another device: offer "Sign out".
  fetch("/api/auth/status").then((r) => r.json()).then((s) => {
    const btn = document.getElementById("mSignOut");
    if (!btn || s.local || !s.signed_in) return;
    btn.hidden = false;
    btn.onclick = async () => {
      await fetch("/api/auth/logout", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      location.href = "/login";
    };
  }).catch(() => {});

  // The app can be installed to the home screen over https (e.g. Tailscale's https address).
  if ("serviceWorker" in navigator && window.isSecureContext && !["127.0.0.1", "localhost"].includes(location.hostname))
    navigator.serviceWorker.register("/sw.js").catch(() => {});
})();
