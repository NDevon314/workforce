(() => {
  const panel = $("#allPanel"), body = $("#allBody"), open = $("#allOpen");
  const number = new Intl.NumberFormat("en", {notation:"compact", maximumFractionDigits:1}).format;
  const active = () => (UI.companies || []).filter(c => !c.archived);
  const waiting = () => active().reduce((n,c) => n + (c.questions || 0), 0);
  window.updateAllCount = () => {
    open.textContent = "All businesses" + (waiting() ? " · " + waiting() : "");
  };
  updateAllCount();
  function inbox(id) {
    panel.close();
    UI.inboxTarget = id;
    if ($("#ibxHistory") && !$("#ibxHistory").hidden) $("#ibxOpen").click();
    goView("inbox");
  }
  const manager = $("#allManager");
  const stamp = ts => new Date(ts * 1000).toLocaleString([], {month:"short", day:"numeric", hour:"numeric", minute:"2-digit"});
  let request, sending = false, timer;
  function drawManager(m) {
    clearTimeout(timer);
    manager.hidden = !m || typeof m.on !== "boolean";
    if (manager.hidden) return;
    manager.innerHTML = `
      <div class="allBar"><strong>Manager</strong>
        <button class="btn" role="switch" aria-label="Automatic manager" aria-checked="${m.on}" data-m="toggle">${m.on ? "On" : "Off"}</button>
        <button class="btn" data-m="run" ${m.busy ? "disabled" : ""}>${m.busy ? "Looking…" : "Look now"}</button>
      </div>
      <small>Look now uses tokens. When on, the manager can stop duplicate tasks and turn off Ultra when Claude runs low. Ultra on Automatic rests by itself instead. It reviews changes at most every six hours.</small>
      ${m.at ? `<p><small>${esc(stamp(m.at))}</small><br>${esc(m.report)}</p>` : ""}
      ${(m.suggestions || []).slice(0,3).map(x => `
        <article><b>${esc(x.name)}</b> · ${esc(x.text)}
          <div>${esc(x.why)}</div>
          ${x.kind === "tell" ? `<blockquote>${esc(x.message)}</blockquote>` : ""}
          <div class="allBar"><button class="btn primary" data-m="do" data-key="${esc(x.id)}">${esc(x.button)}</button>
            <button class="btn" data-m="dismiss" data-key="${esc(x.id)}">Dismiss</button></div>
        </article>`).join("")}
      ${m.did?.length ? `<details><summary>What the manager did (${m.did.length})</summary>
        ${m.did.map(x => `<article><small>${esc(stamp(x.at))}</small> ${esc(x.text)}
          ${x.undo ? `<button class="btn" data-m="undo" data-key="${esc(x.id)}">Undo</button>` : ""}</article>`).join("")}
        </details>` : ""}
      <div role="status"></div>`;
    manager.onclick = async e => {
      const b = e.target.closest("[data-m]");
      if (!b || sending) return;
      const {m:action, key} = b.dataset;
      const x = m.suggestions?.find(item => item.id === key);
      const path = key ? "/" + encodeURIComponent(key) + "/" + action : action === "run" ? "/run" : "";
      sending = true;
      manager.querySelectorAll("button").forEach(el => el.disabled = true);
      manager.querySelector("[role=status]").textContent = action === "run" ? "Looking…" : "Saving…";
      try {
        await post("/api/manager" + path, action === "toggle" ? {on:!m.on} : {});
        if (panel.open && x?.kind === "answer" && action === "do") inbox(x.business);
      } catch (error) {
        if (panel.open) {
          manager.querySelector("[role=status]").textContent = error.message + " Try Refresh.";
          manager.querySelectorAll("button").forEach(el => el.disabled = true);
        }
        return;
      } finally {
        sending = false;
      }
      if (panel.open) refresh();
    };
    if (m.busy) timer = setTimeout(() => { if (panel.open && !sending) refresh(); }, 10000);
  }
  async function refresh() {
    if (sending) return;
    clearTimeout(timer);
    manager.hidden = true;
    request?.abort();
    const ctrl = request = new AbortController();
    const read = async path => {
      const r = await fetch("/api/" + path, {cache:"no-store", signal:ctrl.signal, headers:coHeaders()});
      if (!r.ok) throw Error();
      return r.json();
    };
    read("manager").then(m => {
      if (request === ctrl && panel.open) drawManager(m);
    }).catch(() => {
      if (!ctrl.signal.aborted) {
        manager.hidden = false;
        manager.textContent = "Manager unavailable. Try Refresh.";
      }
    });
    body.textContent = "Loading…";
    try {
      const [list, activity, daily] = await Promise.all([
        read("companies"), read("activity").catch(() => ({})), read("daily-tokens").catch(() => ({}))
      ]);
      if (ctrl !== request || !panel.open) return;
      UI.companies = list.companies || [];
      renderCompanies();
      const rows = active().sort((a,b) => (b.questions || 0) - (a.questions || 0));
      const all = allPause(rows), windows = S.settings?.claude_plan?.windows || {};
      const pct = key => {
        const p = liveWin(windows[key], Date.now()/1000).pct;
        return p == null ? "—" : Number(p) + "%";
      };
      body.innerHTML = `
        <div class="allStats"><strong>${waiting()} waiting for you</strong>
          <span>Claude used · 5 hours <b>${pct("five_hour")}</b> · Week <b>${pct("seven_day")}</b></span>
          <span>Tokens today <b>${daily.total == null ? "—" : number(daily.total)}</b></span></div>
        <div class="allBar">
          <button class="btn" data-bulk="pause" ${all.pause ? "" : "disabled"}>Pause all</button>
          <button class="btn" data-bulk="resume" title="Only businesses paused together" ${all.resume ? "" : "disabled"}>Resume all</button>
          <button class="btn" data-bulk="off" ${ultraOn() ? "" : "disabled"}>Ultra off for all</button>
        </div>` + rows.map(c => {
          const now = activity.businesses?.find(b => b.id === c.id)?.now?.text;
          const day = daily.businesses?.find(b => b.id ? b.id === c.id :
            b.name === c.name && rows.filter(x => x.name === c.name).length === 1);
          const share = daily.total ? Math.round(100 * day?.tokens / daily.total) : 0;
          return `<section class="allRow" data-id="${esc(c.id)}">
            <div><button class="allLink" data-act="open">${esc(c.name)}</button>
              <div>${esc(c.paused ? "Paused" : now || (activity.businesses ? "No update yet" : "Activity unavailable"))}</div>
              ${c.questions ? `<button class="btn primary" data-act="inbox">Review ${Number(c.questions)} waiting</button>` : ""}</div>
            <div>${day ? number(day.tokens) + " tokens · " + share + "%" : "Tokens unavailable"}
              <div>Ultra ${c.ultra ? "on" : "off"}</div></div>
            <button class="btn" data-act="toggle" data-paused="${!!c.paused}">${c.paused ? "Resume" : "Pause"}</button></section>`;
        }).join("");
    } catch {
      if (!ctrl.signal.aborted) body.textContent = "Couldn’t load businesses. Try Refresh.";
    }
  }
  open.onclick = () => { panel.showModal(); refresh(); };
  $("#allClose").onclick = () => panel.close();
  $("#allRefresh").onclick = refresh;
  panel.onclose = () => { request?.abort(); clearTimeout(timer); };
  for (const id of ["showTokens","showActivity"]) $("#"+id).addEventListener("click", () => panel.close(), true);
  body.onclick = async e => {
    const btn = e.target.closest("button");
    if (!btn) return;
    const id = btn.closest("section")?.dataset.id;
    const {act,bulk} = btn.dataset;
    if (act === "open") { panel.close(); switchCompany(id); return; }
    if (act === "inbox") return inbox(id);
    if (act === "toggle" && !!active().find(c => c.id === id)?.paused !== (btn.dataset.paused === "true")) {
      return refresh();
    }
    body.inert = true;
    try {
      if (bulk === "off") await ultraOffAll();
      else if (bulk) await togglePauseAll(bulk);
      else if (act === "toggle") await togglePause(id);
    } finally {
      body.inert = false;
      if (panel.open) refresh();
    }
  };
})();
