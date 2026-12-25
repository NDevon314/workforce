(() => {
  const menu = document.createElement("dialog");
  menu.className = "outputDialog";
  menu.id = "appMenu";
  menu.setAttribute("aria-labelledby", "appMenuTitle");
  menu.innerHTML = `<div class="aihead"><h3 id="appMenuTitle">Workforce</h3><button class="btn" data-dismiss>Close</button></div>
    <div id="appOptions">
      <button class="btn" id="releaseList" hidden></button>
      <button class="btn" id="problemReport">Copy problem report</button>
      <div class="row"><button class="btn" id="restartApp">Restart</button><button class="btn" id="exitApp">Quit</button></div>
    </div>
    <div id="appDetails" hidden></div><div role="alert"></div>`;
  const notice = document.createElement("div");
  notice.id = "restartNotice";
  notice.hidden = true;
  notice.innerHTML = `<span role="status"></span><button class="btn" id="cancelRestart">Cancel</button>
    <button class="btn" id="forceRestart">Restart now</button>`;
  document.body.append(menu, notice);
  const buttons = document.querySelectorAll("[data-app-menu]");
  const details = $("#appDetails"), options = $("#appOptions"), releases = $("#releaseList");
  const error = $("[role=alert]", menu);
  let generation = 0;
  for (const button of buttons) button.onclick = () => {
    generation++;
    $("#appMenuTitle").textContent = "Workforce";
    error.textContent = "";
    details.replaceChildren();
    options.hidden = false;
    details.hidden = true;
    menu.showModal();
  };
  $("[data-dismiss]", menu).onclick = () => menu.close();
  menu.onclose = () => { generation++; details.replaceChildren(); };
  $("#exitApp").onclick = () => { menu.close(); quitWorkforce(); };
  function show(title) {
    options.hidden = true;
    details.hidden = false;
    $("#appMenuTitle").textContent = title;
    error.textContent = "";
    details.replaceChildren();
    return ++generation;
  }
  $("#problemReport").onclick = async () => {
    const current = show("Problem report");
    details.textContent = "Preparing report…";
    try {
      const report = await api("GET", "/api/problem-report");
      if (current !== generation) return;
      details.innerHTML = `Review before sharing.<textarea readonly aria-label="Problem report"></textarea>
        <button class="btn primary">Copy report</button><span role="status"></span>`;
      const box = $("textarea", details);
      box.value = report.text;
      $("button", details).onclick = async () => {
        const status = $("[role=status]", details);
        try {
          await navigator.clipboard.writeText(box.value);
          status.textContent = "Copied";
        } catch {
          box.select();
          status.textContent = "Use your device’s Copy command to copy the selected report.";
        }
      };
    } catch (e) { if (current === generation) details.textContent = e.message; }
  };
  function mark(unseen) {
    for (const el of [...buttons, releases]) el.classList.toggle("unseen", unseen);
  }
  api("GET", "/api/whats-new").then(data => {
    releases.hidden = false;
    releases.textContent = "What’s new · " + data.version;
    mark(data.unseen);
    releases.onclick = async () => {
      const current = show("What’s new");
      for (const entry of data.entries) {
        const heading = document.createElement("strong"), list = document.createElement("ul");
        heading.textContent = [entry.version, entry.date].filter(Boolean).join(" · ");
        for (const item of entry.items) {
          const li = document.createElement("li");
          li.textContent = item;
          list.append(li);
        }
        details.append(heading, list);
      }
      if (!details.childElementCount) details.textContent = "Workforce " + data.version;
      if (!data.unseen) return;
      try {
        await api("POST", "/api/whats-new/seen");
        mark(data.unseen = false);
      } catch (e) { if (current === generation) error.textContent = e.message; }
    };
  }).catch(() => {});
  const cancel = $("#cancelRestart"), force = $("#forceRestart"), restart = $("#restartApp");
  let timer, revision = 0, busy = false;
  async function refresh(method = "GET", minutes) {
    if (busy && method === "GET") return;
    const current = ++revision;
    clearTimeout(timer);
    const mutation = method !== "GET";
    if (mutation) busy = restart.disabled = cancel.disabled = force.disabled = true;
    try {
      if (mutation) {
        await api(method, "/api/restart", method === "POST" ? { minutes, start_again: true } : undefined);
        menu.close();
      }
      const state = await api("GET", "/api/restart");
      if (current !== revision) return;
      notice.hidden = !state.active && !state.closing;
      restart.hidden = !notice.hidden;
      cancel.hidden = force.hidden = !!state.closing;
      const count = state.waiting?.length || 0;
      $("[role=status]", notice).textContent = state.closing || !count ? "Restarting Workforce…"
        : "Restarting when " + count + (count === 1 ? " person reaches" : " people reach") + " a stopping point";
    } catch (e) {
      if (menu.open) error.textContent = e.message;
    } finally {
      if (current !== revision) return;
      if (mutation) busy = restart.disabled = cancel.disabled = force.disabled = false;
      clearTimeout(timer);
      timer = setTimeout(refresh, notice.hidden ? 60000 : 2500);
    }
  }
  restart.onclick = () => {
    if (confirm("Restart Workforce? Staff have up to 10 minutes to reach a stopping point.")) refresh("POST", 10);
  };
  cancel.onclick = () => refresh("DELETE");
  force.onclick = () => {
    if (confirm("Restart now? This may interrupt work in progress.")) refresh("POST", 0);
  };
  refresh();
})();
