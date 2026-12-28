(() => {
  const list = $("#prefList"), note = $("#prefNote"), box = $("#storageBody"), message = $("#storageNote");
  const storage = "/api/setup/storage", prefs = "/api/setup/preferences";
  const button = (id, label, primary = false) =>
    `<button type="button" id="${id}" class="btn${primary ? " primary" : ""}">${label}</button>`;
  const size = bytes => {
    if (bytes == null) return "Checking size…";
    const unit = bytes >= 1e12 ? "TB" : bytes >= 1e9 ? "GB" : "MB";
    return +(bytes / ({TB:1e12, GB:1e9, MB:1e6}[unit])).toFixed(1) + " " + unit;
  };

  // Keep the original controls, event handlers and section links.
  for (const [id, title] of Object.entries({
    agentSetup:"Agents and models", access:"Claude API key", machines:"Computers and graphics cards",
    remoteSec:"Phone and remote access", apprSec:"Approvals", backups:"Backups", advanced:"Advanced settings"
  })) {
    const section = document.getElementById(id), group = document.createElement("details");
    group.className = "group";
    group.innerHTML = "<summary>" + title + "</summary>";
    $(".setup").append(group);
    group.append(section);
    const heading = section.querySelector("h2");
    if (heading.querySelector(".badge")) heading.firstChild.textContent = "";
    else heading.hidden = true;
  }
  function jump() {
    const section = document.getElementById(location.hash.slice(1));
    if (!section) return;
    const group = section.closest(".group");
    if (group) group.open = true;
    (group || section).scrollIntoView();
  }
  window.addEventListener("hashchange", jump);
  jump();

  function travelNote(heading) {
    const line = document.createElement("small");
    line.className = "travelNote";
    line.textContent = "These choices follow you to your other system.";
    heading.after(line);
  }
  for (const heading of document.querySelectorAll("#apprSec h2, #reachBox .section-h")) travelNote(heading);

  function renderPrefs(data) {
    list.replaceChildren();
    for (const group of data.groups) {
      const heading = document.createElement("h3");
      heading.textContent = group.title;
      list.append(heading);
      if (!["This computer", "Backups"].includes(group.title)) travelNote(heading);
      for (const item of group.items) {
        const row = document.createElement("label");
        row.className = "prefRow";
        row.innerHTML = `<span>${esc(item.label)}${item.help ? "<small>" + esc(item.help) + "</small>" : ""}
          ${item.waiting ? '<small class="warn">Saved · Takes effect after restart</small>' :
            item.restart ? "<small>Changes take effect after restart</small>" : ""}</span>`;
        const toggle = item.kind === "switch", time = item.kind === "time";
        const control = document.createElement(toggle || time ? "input" : "select");
        control.setAttribute("aria-label", item.label);
        if (time) {
          control.type = "time";
          control.value = item.value;
        } else if (toggle) {
          control.type = "checkbox";
          control.setAttribute("role", "switch");
          control.checked = item.value;
        } else {
          item.options.forEach((o,i) => control.add(new Option(o.label, i, false, o.value === item.value)));
        }
        row.append(control);
        list.append(row);
        control.onchange = async () => {
          const value = toggle ? control.checked : time ? control.value : item.options[control.selectedIndex].value;
          const index = [...list.querySelectorAll("input,select")].indexOf(control);
          list.querySelectorAll("input,select").forEach(el => el.disabled = true);
          note.textContent = "Saving…";
          try {
            const saved = await call("POST", prefs, {key:item.key, value});
            renderPrefs(saved);
            note.textContent = "Saved";
            note.className = "ok";
          } catch (e) {
            renderPrefs(data);
            note.textContent = "Could not save. " + e.message;
            note.className = "bad";
          }
          list.querySelectorAll("input,select")[index]?.focus({preventScroll:true});
          if (note.className === "bad") note.scrollIntoView({block:"nearest"});
        };
      }
    }
  }
  async function loadPrefs() {
    try {
      renderPrefs(await call("GET", prefs));
      if (!location.hash || location.hash === "#storage") return;
      jump();
    } catch (e) {
      list.innerHTML = button("retryPrefs","Try again");
      note.textContent = e.message;
      $("#retryPrefs").onclick = () => { note.textContent = ""; loadPrefs(); };
    }
  }

  let timer, revision = 0;
  function error(e) {
    message.className = "bad";
    message.textContent = e.message;
  }
  async function update(action, data) {
    clearTimeout(timer);
    const current = ++revision;
    if (data) box.querySelectorAll("button,input").forEach(el => el.disabled = true);
    try {
      const result = await call(data ? "POST" : "GET", storage + (action || ""), data);
      if (current !== revision) return;
      if (!result?.path) { if (data) return await update(); throw new Error("Folder information unavailable."); }
      renderStorage(result);
    } catch (e) {
      if (current !== revision) return;
      error(e);
      if (!data) {
        box.innerHTML = button("retryStorage","Check again");
        $("#retryStorage").onclick = () => update();
      } else box.querySelectorAll("button,input").forEach(el => el.disabled = false);
    }
  }
  function renderStorage(s) {
    clearTimeout(timer);
    message.className = message.textContent = "";
    const m = s.move, old = s.old_copy;
    const current = `<div><strong>${esc(s.path)}</strong><small>${size(s.size_bytes)}${s.size_bytes == null ? "" : " used"} · ${size(s.free_bytes)} free</small></div>`;
    if (m && m.state !== "failed") {
      const ready = m.state === "ready";
      box.innerHTML = current + `<div>${ready ? "Ready to switch to" : "Copying to"} <strong>${esc(m.to)}</strong></div>` +
        (ready ? button("finishMove","Restart to finish",true) :
          `<progress aria-label="Copy progress" ${m.total_bytes ? 'max="' + Number(m.total_bytes) + '" value="' + Number(m.done_bytes) + '"' : ""}></progress>
           <small>${m.total_bytes && m.done_bytes >= m.total_bytes ? "Comparing the copy with your files." : `${size(m.done_bytes)} of ${size(m.total_bytes)} copied.`} Staff can keep working.</small>`) +
        button("cancelMove","Cancel move");
      if (ready) $("#finishMove").onclick = async () => {
        if (!confirm("Restart Workforce to switch folders? Staff have up to 5 minutes to reach a stopping point.")) return;
        try {
          await call("POST","/api/restart",{minutes:5,start_again:true});
          location.assign("/");
        } catch (e) { error(e); }
      };
      else timer = setTimeout(() => update(), 2000);
      $("#cancelMove").onclick = () => {
        if (confirm("Cancel this move and keep using the current folder?")) update("/cancel",{});
      };
      return;
    }
    box.innerHTML = '<div class="placeRow">' + current + button("changeFolder","Change folder") + '</div>';
    if (m?.error) error(new Error(m.error));
    if (old) {
      box.insertAdjacentHTML("beforeend", `<div class="placeRow"><div>Old copy · ${esc(old.path)}<small>${size(old.size_bytes)} · Check the new folder before deleting this copy.</small></div>
        ${button("deleteCopy","Delete old copy")}</div>`);
      $("#deleteCopy").onclick = () => {
        if (confirm("Permanently delete the old copy at " + old.path + "? This cannot be undone."))
          update("/delete_old",{path:old.path});
      };
    }
    $("#changeFolder").onclick = () => choose(s);
    if (s.size_bytes == null || (old && old.size_bytes == null)) timer = setTimeout(() => update(), 3000);
  }
  function choose(s) {
    clearTimeout(timer);
    ++revision;
    message.textContent = "";
    box.innerHTML = `<form><div class="row">${s.drives.map((d,i) =>
      `<button type="button" class="btn" data-drive="${i}">${esc(d.label && d.label !== d.path ? d.path + " " + d.label : d.path)} · ${size(d.free_bytes)} free</button>`).join("")}</div>
      <label for="newPath">Folder on the computer running Workforce</label>
      <input id="newPath" required spellcheck="false" value="${esc(s.path)}">
      <div class="row"><button class="btn primary">Check folder</button>${button("keepFolder","Cancel")}</div></form>`;
    const input = $("#newPath");
    input.focus();
    input.select();
    box.querySelectorAll("[data-drive]").forEach(b => b.onclick = () => {
      input.value = s.drives[b.dataset.drive].path;
      input.focus();
    });
    $("#keepFolder").onclick = () => { ++revision; renderStorage(s); };
    box.querySelector("form").onsubmit = async e => {
      e.preventDefault();
      const current = ++revision;
      input.disabled = true;
      box.querySelectorAll("button:not(#keepFolder)").forEach(b => b.disabled = true);
      message.textContent = "Checking…";
      try {
        const checked = await call("POST",storage + "/check",{path:input.value.trim()});
        if (revision !== current) return;
        if (!checked.ok || !checked.path) throw new Error(checked.why || "Choose a different folder.");
        message.textContent = "";
        box.innerHTML = `<div>Copy all businesses to <strong>${esc(checked.path)}</strong>?
          <small>${size(checked.needs_bytes)} needed · ${size(checked.free_bytes)} free</small></div>
          <p>Staff can keep working. You’ll restart Workforce to switch folders. The old copy stays until you delete it.</p>
          <div class="row">${button("startCopy","Start copying",true)}${button("backFolder","Back")}</div>`;
        $("#startCopy").onclick = () => update("",{path:checked.path});
        $("#backFolder").onclick = () => choose(s);
      } catch (err) {
        if (revision !== current) return;
        error(err);
        box.querySelectorAll("input,button").forEach(el => el.disabled = false);
        input.focus();
      }
    };
  }
  loadPrefs();
  update();
})();
