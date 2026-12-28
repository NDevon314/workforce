(() => {
  const view = $("#view-reports");
  view.innerHTML = '<div class="reportShelf"><header><h2>Reports</h2><select aria-label="Filter reports by business"></select><button class="btn small">Refresh</button></header><div class="reportRows"></div></div>';
  const list = $(".reportRows", view), filter = $("select", view);
  let rows = [], names = {}, seq = 0, reading = 0, selected, timer;
  function draw() {
    const items = rows.filter(r => !filter.value || filter.value === r.company);
    list.innerHTML = items.map(r => {
      const date = new Date(r.ts * 1000);
      return '<button class="reportRow" aria-expanded="false"><small>' +
        (r.unread ? '<b>Unread</b> ' : '') + esc(names[r.company]) + ' &middot; ' +
        esc(date.toLocaleString([], {dateStyle:"medium", timeStyle:"short"})) + '</small><strong>' +
        esc(r.title) + '</strong><span>' + esc(r.preview) + '</span></button>';
    }).join("") || '<p class="empty">Finished requests and research reports will appear here.</p>';
    Array.from(list.querySelectorAll("button")).forEach((button,i) => {
      button.onclick = () => expand(button, items[i]);
      if (selected && selected.id === items[i].id && selected.company === items[i].company) expand(button, items[i]);
    });
  }
  async function expand(button, r) {
    const n = ++reading;
    const was = button.getAttribute("aria-expanded") === "true";
    list.querySelector("article")?.remove();
    list.querySelector('[aria-expanded="true"]')?.setAttribute("aria-expanded","false");
    selected = was ? null : r;
    if (was) return;
    button.setAttribute("aria-expanded","true");
    const article = document.createElement("article");
    article.textContent = "Opening report...";
    button.after(article);
    button.scrollIntoView({block:"nearest"});
    try {
      const data = await api("POST", "/api/reports/open?" + new URLSearchParams({company:r.company,id:r.id}), null, r.company);
      if (n !== reading || !article.isConnected) return;
      article.innerHTML = '<div>' + linkPaths(data.text, r.company) + '</div>';
      for (const path of data.files) {
        const file = document.createElement("button");
        file.className = "btn small"; file.textContent = "Open " + path;
        file.dataset.fp = path; file.dataset.fpco = r.company;
        article.append(file);
      }
      r.unread = false;
      $("b", button)?.remove();
      button.scrollIntoView({block:"start"});
    } catch (e) { article.textContent = e.message; }
  }
  let pending;
  async function show(hit = pending) {
    pending = null;
    const n = ++seq;
    if (!rows.length) list.textContent = "Loading reports...";
    try {
      const data = await api("GET", "/api/reports");
      if (n !== seq) return;
      rows = data.reports; names = data.companies;
      const previous = filter.value;
      filter.replaceChildren(new Option("All businesses",""), ...Object.entries(names).map(([id,name]) => new Option(name,id)));
      if (hit) selected = rows.find(r => r.id === hit.id && r.company === hit.company_id);
      else if (names[previous]) filter.value = previous;
      draw();
      if (hit && !selected) showRecord("Report", '<div class="box">' + linkPaths(hit.snippet || "Report unavailable.",hit.company_id) + '</div>');
    } catch (e) { if (n === seq) list.textContent = e.message; }
  }
  filter.onchange = () => { selected = null; draw(); };
  $("header button", view).onclick = () => show();
  window.wfReports = {show, open(hit) {
    pending = hit;
    goView("reports");
    if (pending) show();
  },
    refresh() { clearTimeout(timer); timer = setTimeout(() => { if (UI.view === "reports" && !selected) show(); }, 500); }};
})();
