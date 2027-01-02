// One check per dashboard load. Keep the form mounted across Inbox refreshes.
window.welcomeInbox = (() => {
  const names = { claude_code: "Claude", codex: "ChatGPT", ollama: "Free on this computer" };
  let initial, done = false, timer, pending, saving = false, ready = false;
  const check = () => api("GET", "/api/welcome");

  function mount(el, first) {
    el.innerHTML = `<form class="welcome">
      <h2>Welcome to Workforce</h2>
      <section id="connectAI" ${first.ais.length ? "" : "hidden"}>
        <h3>Connect one AI</h3>
        <p>One is enough. Claude and ChatGPT use your plan’s allowance.</p>
        <div class="aiChoices"></div>
        <p id="aiNote" role="status"></p>
        <a href="/setup#agentSetup" target="_blank" rel="noopener">Open Settings</a>
      </section>
      <label>Business name<input name="business" required placeholder="Kite Workshop" autocomplete="organization"></label>
      <label>What should your team do?<textarea name="brief" data-draft="welcome" rows="3" required placeholder="Find three ways to sell handmade kites to local schools."></textarea></label>
      <p style="overflow-wrap:anywhere"><span id="savePlace"></span><a href="/setup#storage" target="_blank" rel="noopener">Save folder and settings</a></p>
      <p id="startReason" role="status"></p>
      <div class="welcomeActions"><button class="btn primary" disabled aria-describedby="startReason">Start</button>
      <button type="button" class="btn" id="skipWelcome">Skip for now</button></div>
    </form>`;
    const form = el.querySelector(".welcome");
    api("GET", "/api/setup/storage").then(s => {
      if (s?.path) form.querySelector("#savePlace").textContent = "Saved in " + s.path + " · ";
    }).catch(() => {});
    document.body.classList.add("welcoming");      // one thing to do: the request box and updates come after
    const { business, brief } = form.elements;
    const start = form.querySelector(".primary"), skip = form.querySelector("#skipWelcome");
    const cards = form.querySelector(".aiChoices"), note = form.querySelector("#aiNote");
    function validate() {
      const missing = [!ready && "connect one AI", !business.value.trim() && "name your business",
        !brief.value.trim() && "describe your team’s task"].filter(Boolean);
      start.disabled = saving || !!missing.length;
      skip.disabled = saving;
      form.querySelector("#startReason").textContent = saving ? "Please wait…" :
        missing.length ? "To start, " + missing.join(", then ") + "." :
        "Your team will look into your request first and bring options to your Inbox.";
    }
    function finish(started) {
      done = true;
      document.body.classList.remove("welcoming");
      clearTimeout(timer);
      window.removeEventListener("focus", refresh);
      form.remove();
      renderInbox();
      if (started) {
        toast("Your team will look into your request first and bring options to your Inbox.", "report");
        api("GET", "/api/state").then(loadSnapshot).catch(() => {});
      }
    }
    async function save(action) {
      if (saving || (action === "start" && start.disabled)) return;
      saving = true;
      validate();
      try {
        await api("POST", "/api/welcome/" + action, action === "start" ?
          { name: business.value.trim(), brief: brief.value.trim() } : {});
        finish(action === "start");
      } catch {
        saving = false;
        validate();
      }
    }
    form.oninput = validate;
    form.onsubmit = e => { e.preventDefault(); save("start"); };
    skip.onclick = () => save("skip");

    function schedule() {
      clearTimeout(timer);
      if (!done && pending) timer = setTimeout(refresh, 3500);
    }
    async function refresh() {
      clearTimeout(timer);
      if (done) return;
      if (document.hidden || !form.offsetWidth || saving) return schedule();
      try {
        const state = await check();
        if (done || saving) return schedule();
        if (!state.show) return finish(false);
        if (pending?.job) {
          const jobs = (await api("GET", "/api/install/jobs")).jobs;
          const job = jobs.find(j => j.id === pending?.job);
          if (job?.status === "failed") {
            note.textContent = job.log.at(-1) || "Installation failed. Check Settings.";
            pending = null;
          }
        }
        await draw(state);
      } catch {
        pending = null;
        note.textContent = "Couldn’t check your connection. Try again.";
      }
    }
    let pick;
    async function draw(state) {
      ready = state.ready;
      validate();
      const current = state.ais.find(a => a.key === pending?.key);
      if (pending && (current?.state !== pending.state || Date.now() > pending.until)) {
        note.textContent = current?.state === "ready" ? names[current.key] + " is ready." :
          current?.state !== pending.state ? "" : "Check Settings for progress or try again.";
        pending = null;
      }
      if (!pick && state.ais.some(a => a.state === "model")) {
        try { pick = (await api("GET", "/api/install/catalog")).models.recommended[0]; }
        catch { note.textContent = "Open Settings to check available models."; }
      }
      if (done) return;
      for (const {key, state: step} of state.ais) {
        let card = cards.querySelector("#welcome-" + key);
        if (!card) {
          card = document.createElement("div");
          card.id = "welcome-" + key;
          card.innerHTML = '<strong></strong><span></span><button type="button" class="btn"></button>';
          cards.append(card);
        }
        card.querySelector("strong").textContent = names[key];
        const button = card.querySelector("button");
        const model = step === "model", login = step === "sign_in", off = step === "start";
        card.querySelector("span").textContent = step === "ready" ? "✓ Ready" :
          model ? (pick ? pick.model + " · " + pick.size : "Choose a model in Settings") :
          login ? "Connect your account" : off ? "Installed, but not running" : key === "ollama" ? "Runs locally with Ollama" : "Install to sign in";
        button.hidden = step === "ready" || (model && !pick);
        button.textContent = login ? "Sign in" : model ? "Download" : off ? "Start" : "Install";
        button.setAttribute("aria-label", button.textContent + " " + names[key]);
        button.onclick = async () => {
          if (saving || button.disabled) return;
          clearTimeout(timer);
          button.disabled = true;
          try {
            const result = off ? await api("POST", "/api/setup/start", {what: "ollama"}) :
              await api("POST", "/api/install/" + (login ? "setup" : model ? "model" : "agent"),
                model ? {model: pick.model, host: null} : {key});
            if (result.ok === false) throw new Error(result.error);
            if (done) return;
            pending = {key, job: result.job?.id, state: step, until: Date.now() + (model ? 3600000 : 600000)};
            note.textContent = result.message || (result.job?.status === "window" ?
              "Follow the instructions in the installer window." : "Working on " + names[key] + "…");
          } catch (error) {
            note.textContent = error.message;
          } finally {
            button.disabled = false;
            schedule();
          }
        };
      }
      schedule();
    }
    if (first.ais.length) window.addEventListener("focus", refresh);
    draw(first);
  }
  return async el => {
    if (done) return false;
    initial ||= check().catch(() => ({show: false}));
    const state = await initial;
    if (!state.show || done) { done = true; return false; }
    if (!el.querySelector(".welcome")) mount(el, state);
    return true;
  };
})();
