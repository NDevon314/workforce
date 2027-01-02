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
  const unavailable = document.createElement("div");
  unavailable.textContent = "Manager unavailable. Try Refresh.";
  const stamp = ts => new Date(ts * 1000).toLocaleString([], {month:"short", day:"numeric", hour:"numeric", minute:"2-digit"});
  let filter = "all";
  let request, managerRevision = 0, sending = false, timer;
  // Keep the composer mounted while reports and other businesses refresh.
  manager.innerHTML = `
    <div class="allBar"><strong>Ask the manager</strong>
      <button class="btn" data-m="forget">Clear chat</button></div>
    <div class="managerLog" role="log" aria-label="Manager conversation"></div>
    <div class="managerCompose">
      <textarea rows="2" maxlength="4000" data-draft="manager" aria-label="Message the manager" placeholder="Which businesses need me today?"></textarea>
      <button class="btn primary" data-m="say">Send</button>
    </div>
    <small>Chat uses cloud tokens even when automatic reviews are off. Suggestions wait for your click.</small>
    <div class="chatActions"></div>
    <div class="managerReport"></div>`;
  const input = manager.querySelector("textarea"), log = manager.querySelector(".managerLog");
  const send = manager.querySelector("[data-m=say]");
  input.oninput = () => send.disabled = sending || input.readOnly || !input.value.trim();
  input.onkeydown = e => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      if (!e.repeat) send.click();
    }
  };
  function drawManager(m) {
    unavailable.remove();
    clearTimeout(timer);
    manager.hidden = !m || typeof m.on !== "boolean";
    if (manager.hidden) return;
    const cards = chat => (m.suggestions || []).filter(x => !!x.chat === chat).map(x => `
        <article><b>${esc(x.name)}</b> · ${esc(x.text)}
          <div>${esc(x.why)}</div>
          ${x.kind === "tell" ? `<blockquote>${esc(x.message)}</blockquote>` : ""}
          <div class="allBar"><button class="btn primary" data-m="do" data-key="${esc(x.id)}">${esc(x.button)}</button>
            <button class="btn" data-m="dismiss" data-key="${esc(x.id)}">Dismiss</button></div>
        </article>`).join("");
    const lines = [...(m.chat || [])];
    if (m.talking) lines.push({who:"you", text:m.talking}, {who:"manager", text:"Thinking…"});
    const history = lines.map(x => `<div class="${x.who === "you" ? "mine" : ""}"><b>${x.who === "you" ? "You" : "Manager"}</b> ${esc(x.text)}</div>`).join("");
    if (log.innerHTML !== history) {
      log.innerHTML = history;
      log.scrollTop = log.scrollHeight;
    }
    manager.querySelector("[data-m=forget]").disabled = false;
    input.readOnly = !!m.talking;
    input.oninput();
    manager.querySelector("[data-m=forget]").hidden = !m.chat?.length || !!m.talking;
    manager.querySelector(".chatActions").innerHTML = cards(true);
    manager.querySelector(".managerReport").innerHTML = `
      <div class="allBar"><strong>Automatic reviews</strong>
        <button class="btn" role="switch" aria-label="Automatic manager" aria-checked="${m.on}" data-m="toggle">${m.on ? "On" : "Off"}</button>
        <button class="btn" data-m="run" ${m.busy ? "disabled" : ""}>${m.busy ? "Looking…" : "Look now"}</button>
      </div>
      <small>Look now uses tokens. When on, the manager can stop duplicate tasks and turn off Ultra when Claude runs low. Ultra on Automatic rests by itself instead. It reviews changes at most every six hours.</small>
      ${m.at ? `<p><small>${esc(stamp(m.at))}</small><br>${esc(m.report)}</p>` : ""}
      ${cards(false)}
      ${m.did?.length ? `<details><summary>What the manager did (${m.did.length})</summary>
        ${m.did.map(x => `<article><small>${esc(stamp(x.at))}</small> ${esc(x.text)}
          ${x.undo ? `<button class="btn" data-m="undo" data-key="${esc(x.id)}">Undo</button>` : ""}</article>`).join("")}
        </details>` : ""}
      <div role="status"></div>`;
    manager.onclick = async e => {
      const b = e.target.closest("[data-m]");
      if (!b || sending) return;
      const {m:action, key} = b.dataset;
      if (action === "forget" && !confirm("Clear the conversation? Pending suggestions will stay.")) return;
      if (action === "say" || action === "forget") {
        const text = input.value;
        if (action === "say" && (!text.trim() || m.talking)) return;
        managerRevision++;
        sending = true;
        input.readOnly = true;
        clearTimeout(timer);
        if (action === "say") {
          input.value = "";
          drawManager({...m, talking:text});
        }
        manager.querySelectorAll("button").forEach(el => el.disabled = true);
        try {
          const result = await post("/api/manager/" + action, action === "say" ? {text} : {});
          sending = false;
          if (action === "say") Drafts.clear("manager");
          drawManager(result);
          if (panel.open) log.scrollTop = log.scrollHeight;
        } catch (error) {
          sending = false;
          input.value = text;
          drawManager(m);
          manager.querySelector("[role=status]").textContent = error.message;
        }
        if (panel.open && panel.matches(":modal") && !panel.ownerDocument.querySelector("dialog:modal:not(#allPanel)"))
          input.focus({preventScroll:true});
        return;
      }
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
    // The sending tab already awaits the POST. Other tabs only need the manager.
    if (!sending && (m.busy || m.talking)) {
      const revision = managerRevision;
      timer = setTimeout(async () => {
        if (!panel.open || sending) return;
        try {
          const r = await fetch("/api/manager", {cache:"no-store", headers:coHeaders()});
          if (!r.ok) throw Error();
          const next = await r.json();
          if (revision === managerRevision && panel.open && !sending) drawManager(next);
        } catch {
          if (revision === managerRevision) manager.querySelector("[role=status]").textContent = "Manager unavailable. Try Refresh.";
        }
      }, m.talking ? 3000 : 10000);
    }
  }
  async function refresh() {
    if (sending) return;
    clearTimeout(timer);
    if (!manager.onclick) manager.hidden = true;
    request?.abort();
    const ctrl = request = new AbortController();
    const read = async path => {
      const r = await fetch("/api/" + path, {cache:"no-store", signal:ctrl.signal, headers:coHeaders()});
      if (!r.ok) throw Error();
      return r.json();
    };
    const revision = ++managerRevision;
    read("manager").then(m => {
      if (revision !== managerRevision) return;
      if (request === ctrl && panel.open && !sending) drawManager(m);
    }).catch(() => {
      if (!ctrl.signal.aborted && revision === managerRevision) {
        $("#allNotices").append(unavailable);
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
      const activityById = new Map((activity.businesses || []).map(b => [b.id,b]));
      const stuck = c => !c.paused && !!(c.stuck || activityById.get(c.id)?.blocked?.length ||
        activityById.get(c.id)?.staff?.some(a => a.state === "blocked"));
      const rows = active().sort((a,b) => (b.latest_question_ts || 0) - (a.latest_question_ts || 0) || (b.questions || 0) - (a.questions || 0) ||
        Number(stuck(b)) - Number(stuck(a)) || Number(!!a.paused) - Number(!!b.paused));
      const filters = [
        ["all", "All", () => true], ["waiting", "Needs you", c => c.questions > 0],
        ["stuck", "Stuck", stuck], ["paused", "Paused", c => c.paused]
      ];
      if (!rows.some(filters.find(([key]) => key === filter)[2])) filter = "all";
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
          <button class="btn" data-bulk="pause" ${all.pause ? "" : "disabled"}>Pause all (${all.pause})</button>
          <button class="btn" data-bulk="resume" title="Only businesses paused together" ${all.resume ? "" : "disabled"}>Resume all (${all.resume})</button>
          <button class="btn" data-bulk="off" ${ultraOn() ? "" : "disabled"}>Ultra off for all (${ultraOn()})</button>
        </div>
        <small class="allScope">These controls apply across businesses, even when filtered. Resume all only restarts those paused together.</small>
        <div class="allBar allFilters" role="group" aria-label="Filter businesses">
          ${filters.map(([key,label,test]) => `<button class="btn" data-filter="${key}"
            aria-pressed="${key === filter}">${label} · ${rows.filter(test).length}</button>`).join("")}
        </div>
        <div class="allEmpty" hidden>No businesses match this filter.</div>` + rows.map(c => {
          const b = activityById.get(c.id), now = b?.now?.text;
          const count = b?.staff?.length ?? c.staff;
          const working = b?.staff?.filter(a => a.state === "working").length ?? c.working;
          const groups = filters.filter(([, ,test]) => test(c)).map(([key]) => key).join(" ");
          const day = daily.businesses?.find(b => b.id ? b.id === c.id :
            b.name === c.name && rows.filter(x => x.name === c.name).length === 1);
          const share = daily.total ? Math.round(100 * day?.tokens / daily.total) : 0;
          return `<section class="allRow" data-groups="${groups}" data-id="${esc(c.id)}">
            <div><button class="allLink" data-act="open">${esc(c.name)}</button>
              <div>${esc(c.paused ? "Paused" : now || (activity.businesses ? "No update yet" : "Activity unavailable"))}</div>
              <div class="allStaff">
                <button class="btn small" data-act="staff" aria-label="Staff at ${esc(c.name)}">Staff${count != null && working != null ? ` · ${working}/${count} working` : ""}</button>
                ${stuck(c) ? '<button class="btn small" data-act="stuck">See what’s stuck</button>' : ""}
              </div>
              ${c.questions ? `<button class="btn primary" data-act="inbox">Review ${Number(c.questions)} waiting</button>` : ""}</div>
            <div>${day ? number(day.tokens) + " tokens · " + share + "%" : "Tokens unavailable"}
              <div>Ultra ${c.ultra ? "on" : "off"}</div></div>
            <button class="btn" data-act="toggle" data-paused="${!!c.paused}">${c.paused ? "Resume" : "Pause"}</button></section>`;
        }).join("");
      applyFilter();
    } catch {
      if (!ctrl.signal.aborted) body.textContent = "Couldn’t load businesses. Try Refresh.";
    }
  }
  function applyFilter() {
    for (const btn of body.querySelectorAll("[data-filter]"))
      btn.setAttribute("aria-pressed", String(btn.dataset.filter === filter));
    for (const row of body.querySelectorAll(".allRow"))
      row.hidden = !row.dataset.groups.split(" ").includes(filter);
    body.querySelector(".allEmpty").hidden = !!body.querySelector(".allRow:not([hidden])");
  }
  open.onclick = () => { filter = "all"; panel.showModal(); panel.scrollTop = 0; refresh(); };
  $("#allClose").onclick = () => panel.close();
  $("#allRefresh").onclick = refresh;
  panel.onclose = () => { request?.abort(); clearTimeout(timer); };

  body.onclick = async e => {
    const btn = e.target.closest("button");
    if (!btn) return;
    const id = btn.closest("section")?.dataset.id;
    const {act,bulk} = btn.dataset;
    if (btn.dataset.filter) {
      filter = btn.dataset.filter;
      applyFilter();
      return;
    }
    if (act === "staff" || act === "stuck") {
      $("#showActivity").dispatchEvent(new CustomEvent("staff", {detail:{id, status:act === "stuck" ? "blocked" : ""}}));
      return;
    }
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
