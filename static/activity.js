(() => {
  const trigger = document.getElementById("showActivity");
  if (!trigger) return;
  const panel = document.createElement("dialog");
  panel.id = "activityPanel";
  panel.setAttribute("aria-labelledby", "activityTitle");
  panel.innerHTML = '<div class="am-head"><h2 id="activityTitle">Staff activity</h2><small role="status"></small><button class="btn">Close</button></div>' +
    '<div class="am-filters"><input type="search" placeholder="Find staff, roles or tasks" aria-label="Search activity">' +
    '<select aria-label="Business"></select><select aria-label="Status"><option value="">All staff</option><option value="working">Working</option>' +
    '<option value="blocked">Stuck</option><option value="waiting">Waiting</option><option value="queued">Up next</option><option value="idle">Idle</option><option value="paused">Paused</option></select></div>' +
    '<div class="am-list"></div>';
  document.body.append(panel);
  const [company, status] = panel.querySelectorAll("select");
  const find = panel.querySelector("input"), list = panel.querySelector(".am-list");
  const stamp = panel.querySelector("small");
  const esc = value => String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
  let data, timer, request, initial;
  function age(ts) {
    if (!ts) return "unknown";
    const s = Math.max(0, Math.floor(data.at - ts));
    return s < 60 ? s + "s ago" : s < 3600 ? Math.floor(s / 60) + "m ago" : Math.floor(s / 3600) + "h ago";
  }
  const ranks = ["blocked", "working", "queued", "waiting", "idle", "paused"];
  function draw() {
    if (!data) return;
    const expanded = new Set([...list.querySelectorAll("details[open]")].map(el => el.dataset.key));
    const personFocused = document.activeElement.hasAttribute("data-person");
    const focus = document.activeElement.closest("details")?.dataset.key;
    const y = list.scrollTop;
    const q = find.value.trim().toLowerCase();
    const match = (...fields) => fields.join(" ").toLowerCase().includes(q);
    let html = "";
    const fold = (b, what, title, inside) => {
      const key = JSON.stringify([b.id, null, what]);
      return '<details class="am-done" data-key="' + esc(key) + '"' + (expanded.has(key) ? ' open' : '') + '><summary>' + esc(title) + '</summary>' + inside + '</details>';
    };
    const priority = b => !b.paused && !b.staff.some(a => a.state === "working") &&
      (b.queued || b.blocked.length || b.questions || b.now?.state === "standstill" || b.staff.some(a => a.task)) ? 0 : 1;
    for (const b of [...data.businesses].sort((a,b) => priority(a) - priority(b))) {
      if (company.value && company.value !== b.id) continue;
      const staff = b.staff.filter(a => (!status.value || status.value === a.state) &&
        match(b.name, a.name, a.role, a.task, a.activity, a.doing, a.reason, ...(a.queue || []), ...(a.recent || []).map(t => t.title)));
      const issues = b.blocked.filter(t => (!status.value || status.value === "blocked") && match(b.name, t.owner, t.title, t.reason));
      if ((q || status.value) && !staff.length && !issues.length) continue;
      const working = b.staff.filter(a => a.state === "working").length;
      html += '<section><h3>' + esc(b.name) + (b.paused ? " · Paused" : "") +
        '</h3>' + (b.now?.text ? '<p class="am-now">' + esc(b.now.text) + '</p>' : '') +
        '<div class="am-count">' + [working + ' of ' + b.staff.length + ' working', b.queued && b.queued + ' up next',
          b.blocked.length && b.blocked.length + ' waiting for something', b.questions && b.questions + ' awaiting your reply'].filter(Boolean).join(' · ') + '</div>';
      if (b.done_today?.length) {
        html += fold(b, "done", "Finished today · " + (b.done_count ?? b.done_today.length), '<div class="am-detail">' +
          b.done_today.map(t => '<p>' + esc(t.title) + ' · ' + esc(t.who) + ' · ' + age(t.at) + '</p>').join("") + '</div>');
      }
      const issue = t => '<div class="am-issue">' + esc(t.title) + ' · ' + esc(t.owner) + (t.reason ? '<small>Waiting for: ' + esc(t.reason) + '</small>' : "") + '</div>';
      html += issues.slice(0, 2).map(issue).join("");
      if (issues.length > 2) html += fold(b, "issues", (issues.length - 2) + " more waiting for something", issues.slice(2).map(issue).join(""));
      let resting = "", rest = 0;       // people with nothing to do, folded so the ones at work stand out
      staff.sort((a, c) => ranks.indexOf(a.state) - ranks.indexOf(c.state) || a.name.localeCompare(c.name));
      for (const a of staff) {
        const key = JSON.stringify([b.id, a.id]);
        const title = a.task || ({idle:"No current assignment",paused:"Paused",waiting:a.activity || "Waiting",queued:"Work queued"})[a.state] || a.activity;
        const sub = a.reason || a.doing || (["working","waiting"].includes(a.state) && a.task ? a.activity : "");
        const row = '<details data-key="' + esc(key) + '"' + (expanded.has(key) ? ' open' : '') + '><summary><span><b>' + esc(a.name) +
          '</b>' + (a.role === a.name ? '' : '<small>' + esc(a.role) + '</small>') + '</span><span class="am-state" data-state="' + esc(a.state) + '">' + esc(({blocked:"Stuck",queued:"Up next"})[a.state] || a.state) +
          '</span><span>' + esc(title) + (a.progress == null ? "" : " · " + esc(a.progress) + "%") +
          (sub ? '<small>' + esc(sub) + '</small>' : '') + '</span><small>Updated ' + age(a.updated) + '</small></summary>' +
          '<div class="am-detail"><button type="button" class="btn small" data-person="' + esc(key) + '">Open staff profile</button>' +
          (a.started ? '<p>Task started ' + age(a.started) + '</p>' : '') +
          (a.inbox ? '<p>Updates to review · ' + esc(a.inbox) + '</p>' : '') +
          (a.summary ? '<p>Last update · ' + esc(a.summary) + '</p>' : '') +
          (a.queue?.length ? '<p>Up next · ' + a.queue.map(esc).join(" → ") + '</p>' : '') +
          (a.steps?.length ? '<p><b>Recent activity</b></p>' + a.steps.map(t => '<p>' + esc(t.text) + ' · ' + age(t.at) + '</p>').join("") :
            a.activity ? '<p>Last activity · ' + esc(a.activity) + '</p>' : '') +
          (a.recent || []).map(t => '<p>' + esc(t.state) + ' · ' + age(t.updated) + ' · ' + esc(t.title) + '</p>').join("") + '</div></details>';
        if (a.state === "idle" && !q && !status.value) { resting += row; rest++; } else html += row;
      }
      if (rest) html += fold(b, "resting", rest + (rest === 1 ? " person" : " people") + " with nothing to do now", resting);
      html += '</section>';
    }
    list.innerHTML = html || '<p>No matching activity.</p>';
    if (focus) [...list.querySelectorAll("details")].find(el => el.dataset.key === focus)?.querySelector(personFocused ? "[data-person]" : "summary")?.focus({preventScroll:true});
    list.scrollTop = y;
  }
  async function refresh() {
    clearTimeout(timer);
    request?.abort();
    if (!panel.open || document.hidden) return;
    const ctrl = request = new AbortController();
    const timeout = setTimeout(() => ctrl.abort(), 12000);
    try {
      const r = await fetch("/api/activity", {signal:ctrl.signal, cache:"no-store"});
      if (!r.ok) throw Error();
      const next = await r.json();
      if (ctrl !== request || !panel.open) return;
      data = next;
      const options = '<option value="">All businesses</option>' + data.businesses.map(b => '<option value="' + esc(b.id) + '">' + esc(b.name) + '</option>').join("");
      if (company.innerHTML !== options) {
        const prev = company.value;
        company.innerHTML = options;
        company.value = data.businesses.some(b => b.id === prev) ? prev : "";
      }
      if (initial) {
        company.value = initial.id;
        status.value = initial.status;
        find.value = "";
        initial = null;
      }
      draw();
      stamp.textContent = "Updated " + new Date(data.at * 1000).toLocaleTimeString();
    } catch {
      if (ctrl === request) stamp.textContent = "Updates unavailable · retrying";
    } finally {
      clearTimeout(timeout);
      if (ctrl === request && panel.open && !document.hidden) timer = setTimeout(refresh, 5000);
    }
  }
  list.onclick = async event => {
    const button = event.target.closest("[data-person]");
    if (!button) return;
    const [business, id] = JSON.parse(button.dataset.person);
    panel.close();
    document.getElementById("allPanel")?.close();
    if (UI.company !== business) switchCompany(business);
    for (let i = 0; i < 100 && !UI.ready && UI.company === business; i++)
      await new Promise(resolve => setTimeout(resolve, 100));
    if (UI.company !== business || panel.open) return;
    if (!UI.ready || !Object.hasOwn(S.agents, id)) return toast("Staff profile unavailable. Try again from Activity.", "alert");
    await selectAgent(id);
  };
  function show(id = "", filter = "") {
    initial = {id, status:filter};
    data = null;
    list.replaceChildren();
    find.value = "";
    company.replaceChildren();
    status.value = filter;
    panel.querySelector("button").textContent = "Back";
    panel.showModal();
    stamp.textContent = "Loading…";
    panel.querySelector("button").focus();
    refresh();
  }
  trigger.onclick = () => show();
  trigger.addEventListener("staff", e => show(e.detail.id, e.detail.status));
  panel.querySelector("button").onclick = () => panel.close();
  panel.onclose = () => { clearTimeout(timer); request?.abort(); request = null; };
  document.addEventListener("visibilitychange", () => { if (panel.open) refresh(); });
  find.oninput = company.onchange = status.onchange = draw;
})();
