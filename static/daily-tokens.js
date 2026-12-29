(() => {
  const button = document.querySelector("#showTokens");
  if (!button) return;
  const panel = document.createElement("dialog");
  panel.id = "tokenPanel";
  panel.setAttribute("aria-labelledby", "tokenHeading");
  panel.innerHTML = '<div class="am-head"><h2 id="tokenHeading">Tokens today</h2><button class="btn">Close</button></div><div class="tokenRows"></div>';
  document.body.append(panel);
  const rows = panel.lastElementChild;
  let request;
  panel.querySelector("button").onclick = () => panel.close();
  panel.onclose = () => request?.abort();

  function show(data) {
    const number = new Intl.NumberFormat("en", {notation:"compact", maximumFractionDigits:1}).format;
    function activity(c) {
      if (!c?.steps) return "";
      const parts = [];
      for (const [key, label] of [["steps", "step"], ["commands", "command"], ["reads", "file read"], ["characters", "output character"]]) {
        if (!c[key]) continue;
        const again = c["repeat_" + key];
        parts.push(number(c[key]) + " " + label + (c[key] === 1 ? "" : "s") + (again ? " (" + number(again) + " repeated)" : ""));
      }
      return "<small>" + esc(parts.join(", ")) + "</small>";
    }
    const totals = '<b>' + number(data.total) + ' tokens today, including cached input.</b>';
    rows.innerHTML = totals + data.businesses.map(b => {
      const share = data.total ? b.tokens * 100 / data.total : 0;
      const fraction = share && share < 0.1 ? 'under 0.1%' : Number(share.toFixed(1)) + '%';
      const since = b.since ? '<small>Tracking since ' + new Date(b.since * 1000).toLocaleTimeString() + '</small>' : '';
      return '<section><strong>' + esc(b.name) + '</strong><b>' + number(b.tokens) + ' · ' + fraction +
        '</b><progress max="100" value="' + share + '"></progress>' + since +
        b.tasks.map(t => '<div><span>' + esc(PlainWords.describe(t.title)) +
          '<small>' + esc(t.people.join(", ")) + (t.references_other ? ' · Possible review of a teammate\'s work' : t.possible_review ? ' · Possible review' : '') +
          '</small>' + activity(t.counts) + '</span><b>' + number(t.tokens) + '</b></div>').join("") + '</section>';
    }).join("");
  }
  button.onclick = async () => {
    const ctrl = request = new AbortController();
    rows.textContent = "Loading…";
    panel.showModal();
    try {
      const response = await fetch("/api/daily-tokens", {cache:"no-store", signal:ctrl.signal});
      if (!response.ok) throw Error();
      const data = await response.json();
      if (request === ctrl && panel.open) show(data);
    } catch {
      if (!ctrl.signal.aborted) rows.textContent = "Could not load usage. Close and reopen to try again.";
    }
  };
})();
