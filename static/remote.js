// Settings page: phone and remote access (password, remote switch, addresses for your phone, signed-in devices).
(() => {
  const $ = (s) => document.querySelector(s);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const show = (el, text, ok) => { el.textContent = text; el.className = "msg " + (ok ? "ok" : "bad"); };
  async function call(method, url, body) {
    const r = await fetch(url, { method, headers: { "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || r.statusText);
    return d;
  }
  let S = null;

  function render() {
    const badge = $("#remBadge");
    if (S.listening) { badge.textContent = "on"; badge.className = "badge ok"; }
    else if (S.configured) { badge.textContent = "on after restart"; badge.className = "badge warn"; }
    else { badge.textContent = "off"; badge.className = "badge"; }
    $("#pwCur").hidden = S.local || !S.has_password;
    $("#pwSave").textContent = S.has_password ? "Change password" : "Save password";
    $("#remToggle").textContent = S.configured ? "Turn off remote access" : "Turn on remote access";
    if (S.restart_needed) show($("#remMsg"), "Restart Workforce to apply: close its window and open it again.", true);
    else if (!S.has_password) show($("#remMsg"), "Save a password first.", false);
    else { $("#remMsg").textContent = ""; $("#remMsg").className = "msg"; }
    const urls = S.listening ? S.urls : S.would_be_urls;
    $("#remUrls").innerHTML = (S.configured || S.listening) && urls.length
      ? `<div class="hint">${S.listening ? "Open one of these on your phone:" : "After the restart, open one of these on your phone:"}</div>` +
        urls.map((u) => `<div class="url"><span class="hint">${esc(u.label)}</span><code>${esc(u.url)}</code>
          <button class="btn small" data-copy="${esc(u.url)}">Copy</button></div>`).join("")
      : "";
    const ts = S.tailscale || {};
    $("#remTs").textContent = !ts.installed
      ? "Tailscale isn't installed on this PC. To use Workforce away from home, install it from tailscale.com/download."
      : ts.running ? `Tailscale is connected${ts.dns_name ? " as " + ts.dns_name : ""}.`
      : "Tailscale is installed but not connected. Open it and sign in.";
    $("#fwRow").hidden = !(S.windows && S.local && S.configured);
    $("#sessCount").textContent = S.sessions === 1 ? "1 device is signed in." : `${S.sessions} devices are signed in.`;
  }

  async function load() {
    try { S = await call("GET", "/api/remote/status"); render(); } catch (e) { show($("#remMsg"), e.message, false); }
  }

  $("#pwSave").onclick = async () => {
    const pw = $("#pwNew").value, pw2 = $("#pwNew2").value;
    if (pw.length < 8) return show($("#pwMsg"), "Use at least 8 characters.", false);
    if (pw !== pw2) return show($("#pwMsg"), "The two passwords don't match.", false);
    try {
      const r = await call("POST", "/api/auth/password", { password: pw, current: $("#pwCur").value });
      $("#pwNew").value = $("#pwNew2").value = $("#pwCur").value = "";
      show($("#pwMsg"), r.message, true); load();
    } catch (e) { show($("#pwMsg"), e.message, false); }
  };
  $("#remToggle").onclick = async () => {
    try {
      const r = await call("POST", "/api/remote/access", { on: !S.configured });
      if (!r.ok) return show($("#remMsg"), r.error, false);
      await load();
    } catch (e) { show($("#remMsg"), e.message, false); }
  };
  $("#fwBtn").onclick = async () => {
    try { const r = await call("POST", "/api/remote/firewall"); show($("#remMsg"), r.message, true); }
    catch (e) { show($("#remMsg"), e.message, false); }
  };
  $("#revokeAll").onclick = async () => {
    if (!confirm("Sign out every phone and other device? This PC stays signed in.")) return;
    try { const r = await call("POST", "/api/auth/revoke_all"); show($("#remMsg"), `Signed out ${r.signed_out} device(s).`, true); load(); }
    catch (e) { show($("#remMsg"), e.message, false); }
  };
  document.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-copy]"); if (!b) return;
    try { await navigator.clipboard.writeText(b.dataset.copy); b.textContent = "Copied"; }
    catch { prompt("Copy this address:", b.dataset.copy); }
  });
  load();
})();
