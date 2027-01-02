(() => {
  const bell = document.querySelector("#notificationBell"), badge = bell.querySelector("span");
  const dialog = document.createElement("dialog");
  dialog.id = "notices";
  dialog.setAttribute("aria-labelledby", "noticeTitle");
  dialog.innerHTML = '<div><h2 id="noticeTitle">Notifications</h2><button class="btn">Close</button></div><section></section>';
  document.body.appendChild(dialog);
  const notify = document.getElementById("notifyBtn");
  if (notify) dialog.insertBefore(notify, dialog.querySelector("section"));
  const list = dialog.querySelector("section");
  dialog.querySelector("button").onclick = () => dialog.close();
  const labels = {message:"Message", question:"Question", alert:"Alert", lesson:"New lesson", briefing:"Briefing", models:"AI models", report:"Report", page:"Update"};
  const api = async (part, data) => {
    const r = await fetch("/api/notifications" + part, data ? {
      method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(data)
    } : {cache:"no-store"});
    if (!r.ok) throw Error("Notifications unavailable");
    return r.json();
  };
  let version = 0;
  function count(n) {
    badge.hidden = !n;
    badge.textContent = n > 99 ? "99+" : String(n);
    bell.setAttribute("aria-label", n ? "Notifications, " + n + " unread" : "Notifications");
  }
  async function refresh() {
    if (document.hidden || dialog.open) return;
    const id = ++version;
    try {
      const data = await api("?count=true");
      if (id === version) count(data.unread);
    } catch { /* The previous count remains until the server is back. */ }
  }
  let timer;
  window.refreshNotices = () => {
    clearTimeout(timer);
    timer = setTimeout(refresh, 250);
  };
  window.savePopup = text => {
    if (!UI.company || !text) return;
    api("", {company:UI.company, text:String(text).slice(0,4000), view:UI.view || ""}).then(refresh).catch(() => {});
  };
  function row(n) {
    const button = document.createElement("button");
    button.className = n.seen ? "" : "fresh";
    const date = new Date(n.ts * 1000);
    const meta = document.createElement("small");
    meta.textContent = [n.seen ? "" : "New", labels[n.kind], n.business, date.toLocaleString([], {dateStyle:"medium",timeStyle:"short"})].filter(Boolean).join("  \u00b7  ");
    button.append(meta, document.createTextNode(plainText(n.text, n.kind)));
    button.onclick = () => {
      dialog.close();
      if (n.kind === "models") return openModels();
      const kind = ["briefing","alert"].includes(n.kind) ? "feed" : n.kind;
      if (window.wfDocuments?.notice(n)) return;
      openHit({kind, id:n.target || "", company_id:n.company, snippet:n.text});
    };
    return button;
  }
  bell.onclick = async () => {
    const id = ++version;
    list.textContent = "Loading notifications...";
    dialog.showModal();
    try {
      const {items, unread} = await api("");
      if (!dialog.open || id !== version) return;
      list.replaceChildren(...items.map(row));
      list.scrollTop = 0;
      if (!items.length) list.textContent = "No notifications yet.";
      if (unread) {
        await api("/read", {through:items[0].id});
        if (id === version) count(0);
      }
    } catch {
      if (!list.querySelector("button")) list.textContent = "Could not load notifications. Close and reopen to try again.";
    }
  };
  dialog.onclose = refresh;
  document.addEventListener("visibilitychange", refresh);
  setInterval(refresh, 15000);
  refresh();
})();
