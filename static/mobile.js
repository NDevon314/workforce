// Phone layout for the Workforce dashboard: a bottom bar switches between the org chart, tasks, files,
// the "Talk" panel (directive box, questions, feed) and "More". Wider screens ignore all of this.
(() => {
  const body = document.body;
  const nav = document.getElementById("mnav");
  if (!nav) return;
  const VIEWS = ["org", "tasks", "messages", "inbox", "files", "gallery", "insights", "brain", "goals", "evals", "tables", "playbook", "import", "audit"];

  function closeDrawer() {
    const lh = document.getElementById("lhist");   // a lesson's history (Playbook): closes when you switch panes
    if (lh && lh.classList.contains("open") && typeof closeLessonHistory === "function") closeLessonHistory();
    const dr = document.getElementById("drawer");
    if (dr && dr.classList.contains("open")) document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
  }

  function setPane(p) {
    body.dataset.mpane = p;
    nav.querySelectorAll("[data-mview]").forEach((b) => {
      const tab = ["inbox", "gallery", "insights", "brain", "goals", "evals", "tables", "playbook", "import", "audit"].includes(p) ? "more" : p;
      b.classList.toggle("on", b.dataset.mview === tab);
    });
    if (VIEWS.includes(p)) {
      const tab = document.querySelector(`.tab[data-view="${p}"]`);
      if (tab && !tab.classList.contains("on")) tab.click();
      else if (p === "messages" && window.wfChat) window.wfChat.show();      // back from Talk: what's on screen is read now
    }
    closeDrawer();
    const view = document.getElementById(VIEWS.includes(p) ? "view-" + p : p === "feed" ? "feed" : "mmore");
    if (view) view.scrollTop = 0;
  }

  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-mview]");
    if (b) { e.preventDefault(); setPane(b.dataset.mview); }
  });
  // Keep the bottom bar in step when a desktop tab is used (e.g. a link elsewhere switches views).
  document.addEventListener("click", (e) => {
    const t = e.target.closest(".tab[data-view]");
    if (t && body.dataset.mpane !== t.dataset.view && VIEWS.includes(t.dataset.view) && body.dataset.mpane !== "feed")
      body.dataset.mpane = t.dataset.view;
  });
  setPane("org");

  // Badge on "Talk" for questions waiting for you.
  const qs = document.getElementById("questions"), badge = document.getElementById("mQ");
  function countQuestions() {
    const n = qs ? qs.querySelectorAll(".q").length : 0;
    badge.hidden = !n;
    badge.textContent = n > 9 ? "9+" : String(n);
  }
  if (qs) new MutationObserver(countQuestions).observe(qs, { childList: true, subtree: true });
  countQuestions();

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
