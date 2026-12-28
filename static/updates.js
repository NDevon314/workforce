// AI models: which version each role runs on, which is out now and what's recommended (model_updates.py).
// Nothing switches by itself: Switch tries the new version first, Go back returns to the one before.
(() => {
  const dialog = document.createElement("dialog");
  dialog.id = "aiModels"; dialog.className = "outputDialog";
  dialog.setAttribute("aria-labelledby", "aiTitle");
  dialog.innerHTML = `<div class="aihead"><h3 id="aiTitle">AI models</h3><button class="btn" data-close>Close</button></div>
    <div class="hint" id="aiSum" role="status"></div><div role="alert"></div><div id="aiRows"></div>
    <div class="row"><button class="btn" data-check>Check now</button></div>`;
  document.body.appendChild(dialog);
  const sum = $("#aiSum", dialog), list = $("#aiRows", dialog), error = $("[role=alert]", dialog);
  let busy = false;
  const people = (n) => `${n} ${n === 1 ? "person" : "people"}`;
  function role(r) {
    const act = (a, label, cls = "") => `<button class="btn ${cls}" data-ai="${a}" data-role="${esc(r.role)}" data-tested="${r.tested ? 1 : ""}" data-model="${esc(a === "back" ? r.back_to : r.to)}">${label}</button>`;
    const fresh = r.state === "new", state = { current: "Newest version", follows: "Updates with its program", unchecked: "Not checked" }[r.state] || "";
    return `<section class="airole${fresh && !r.not_now ? " new" : ""}"><div><b>${esc(r.name)}</b> <small>${people(r.staff)}${r.own_choice ? `, ${r.own_choice} more with their own model` : ""}</small></div>
      <div>${fresh ? `${esc(r.now)} → <b>${esc(r.to_name)}</b>` : `${esc(r.now)} <small>${state}</small>`}</div>
      ${r.why ? `<small>${esc(r.why)}</small>` : ""}
      ${fresh || r.back ? `<div class="aibtns">${fresh ? act("switch", `Switch to ${esc(r.to_name)}`, r.not_now ? "" : "primary") : ""}${fresh && !r.not_now ? act("not-now", "Not now") : ""}${r.back ? act("back", `Go back to ${esc(r.back)}`) : ""}</div>` : ""}</section>`;
  }
  function draw(d) {
    const fresh = d.roles.filter((r) => r.state === "new" && !r.not_now), used = (r) => r.staff || r.own_choice;
    const rank = (r) => (fresh.includes(r) ? 0 : 2) + (used(r) ? 0 : 1);
    sum.textContent = (fresh.length ? `${fresh.length} ${fresh.length === 1 ? "role has" : "roles have"} a suggested switch.` : "No switch is suggested.")
      + (d.checked ? ` Last checked ${new Date(d.checked * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}.` : " Not checked online yet.");
    const progs = d.programs.map((p) => `<section class="airole"><div><b>${esc(p.name)}</b> <small>${esc(p.have || "version unknown")}</small></div>
      <small>${p.new ? `${esc(p.latest)} is out. To update, close Workforce and run this in a terminal: <code>${esc(p.how)}</code>` : p.latest && p.have ? "Newest version" : "Couldn't compare versions"}</small></section>`).join("");
    const local = (d.local || []).map((m) => `<section class="airole"><div><b>${esc(m.model)}</b> <small>${m.gb} GB download · updated ${new Date(m.updated * 1000).toLocaleDateString([], { dateStyle: "medium" })}</small></div>
      <small>${esc(m.what)}</small><small>${m.have ? "You have this one." : `Fits your card. Not tested by Workforce. Get it on the <a href="/setup#agentSetup">Settings page</a>.`}</small></section>`).join("");
    list.innerHTML = [...d.roles].sort((a, b) => rank(a) - rank(b)).map(role).join("") + (local ? `<h4>Popular local models that fit your ${d.card_gb} GB card</h4>${local}` : "") + (progs ? `<h4>Agent programs</h4>${progs}` : "");
  }
  async function go(part, body, say) {
    if (busy) return;
    busy = true; error.textContent = ""; sum.textContent = say;
    dialog.querySelectorAll("[data-ai],[data-check]").forEach((b) => { b.disabled = true; });
    try { draw(await api(body ? "POST" : "GET", "/api/model-updates" + part, body)); }
    catch (e) {
      error.textContent = e.message; sum.textContent = "";
      dialog.querySelectorAll("[data-ai],[data-check]").forEach((b) => { b.disabled = false; });
    } finally { busy = false; $("[data-check]", dialog).disabled = false; }
  }
  window.openModels = () => { if (!dialog.open) dialog.showModal(); list.textContent = ""; go("", null, "Loading..."); };
  dialog.onkeydown = (e) => e.stopPropagation();
  dialog.onclick = (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    if ("close" in b.dataset) return dialog.close();
    if ("check" in b.dataset) return go("/check", {}, "Checking what's out now...");
    if (b.dataset.ai) go("/" + b.dataset.ai, { role: b.dataset.role, model: b.dataset.model },
      { switch: b.dataset.tested ? "Trying the new version first. This can take a minute..." : "Switching...", back: "Going back...", "not-now": "Saving..." }[b.dataset.ai]);
  };
  document.addEventListener("click", (e) => {
    if (!e.target.closest("[data-models]")) return;
    e.preventDefault(); e.stopPropagation();
    const m = $("#moreViews"); if (m) m.open = false;
    window.openModels();
  }, true);
})();
