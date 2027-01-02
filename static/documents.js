// Documents share the business's existing decisions and output records.
(() => {
  const view = $("#view-documents");
  if (!view) return;
  const dialog = document.createElement("dialog");
  dialog.className = "docReader";
  dialog.setAttribute("aria-label", "Document reader");
  document.body.append(dialog);
  const groups = ["Plan", "Pitch", "Design", "Art", "Reports"];
  const needs = d => !d.older && !d.held && (d.qid || /^(Needs|Changed)/.test(d.state));
  const date = ts => new Date(ts * 1000).toLocaleString([], {dateStyle:"medium", timeStyle:"short"});
  const tag = d => `<span class="docTag ${needs(d) ? "attention" : d.state === "Approved" ? "approved" : ""}">${esc(d.held ? "Waiting until you resume" : d.state)}</span>`;
  const glyph = `<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="M5 3h9l5 5v13H5zM14 3v6h5M9 13h6M9 17h5"/></svg>`;
  let biz, rows = [], seq = 0, page = 0, group = "", timer, current, order, selection = "";
  const drafts = new Map();
  const key = d => JSON.stringify([d.biz,d.path]);
  const attentionFirst = list => [...new Set(list.map(d => d.group))].map(g => {
    const items = list.filter(d => d.group === g);
    return `<section><h3>${esc(g)} <small>${items.length}</small></h3>${items.map(d => `
      <button type="button" class="docRow" data-document="${esc(d.path)}">
        <span class="docIcon">${glyph}</span><span class="docInfo"><strong>${esc(d.title)}</strong>
        <span>${esc(d.summary)}</span><small>${esc(d.author)} · ${date(d.ts)}</small></span>${tag(d)}
      </button>`).join("")}</section>`;
  }).join("");
  function draw() {
    const filtered = rows.filter(d => !group || d.group === group);
    const older = filtered.filter(d => d.older), first = filtered.filter(needs);
    const expanded = !!$("details[open]", view);
    const html = `<div class="docShelf"><h2>Documents</h2>
      <p>${rows.some(needs) ? "Start with the documents waiting for your review." : "Read plans, pitches and reports from your team."}</p>
      <div class="docFilters">${["",...groups].filter(g => !g || rows.some(d => d.group === g)).map(g =>
        `<button class="chip" data-docgroup="${g}" aria-pressed="${group === g}">${g || "All"}</button>`).join("")}</div>
      ${first.length ? `<div class="docNeeds"><h4>Needs your review · ${first.length}</h4>${attentionFirst(first)}</div>` : ""}
      ${attentionFirst(filtered.filter(d => !d.older && !needs(d)))}
      ${older.length ? `<details ${expanded ? "open" : ""}><summary>Older (${older.length})</summary>${attentionFirst(older)}</details>` : ""}
      ${!rows.length ? '<div class="empty">No documents yet. When your team shares a document, it will appear here.</div>' : ""}</div>`;
    if (view.dataset.render !== html) {
      view.innerHTML = html;
      view.dataset.render = html;
    }
  }
  async function refresh() {
    const id = ++seq, co0 = UI.company;
    if (biz !== co0) {
      biz = co0; rows = []; group = ""; view.replaceChildren(); delete view.dataset.render;
      if (dialog.open) dialog.close();
      document.querySelectorAll("[data-doc-count]").forEach(el => el.hidden = true);
    }
    try {
      const data = await api("GET", "/api/documents", null, co0);
      if (seq !== id || co0 !== UI.company) return;
      rows = data.documents;
      // A pause in another window can change the decision while the reader stays open.
      if (dialog.open && current?.biz === co0 && current.qid) {
        const row = rows.find(r => r.path === current.path && r.qid === current.qid);
        if (row && row.held !== current.held) {
          remember();
          const scroll = $(".docScroll", dialog).scrollTop;
          const typing = document.activeElement === $("textarea", dialog);
          render({...current, held:row.held});
          $(".docScroll", dialog).scrollTop = scroll;
          if (typing) $("textarea", dialog).focus({preventScroll:true});
        }
      }
      if (!rows.some(d => d.group === group)) group = "";
      const count = rows.filter(needs).length;
      document.querySelectorAll("[data-doc-count]").forEach(el => {
        el.hidden = !count; el.textContent = count; el.setAttribute("aria-label", count + " awaiting review");
      });
      if (UI.view === "documents") draw();
    } catch {
      if (seq === id && UI.view === "documents") {
        delete view.dataset.render;
        view.innerHTML = '<div class="empty">Could not load documents. <button class="btn" data-docretry>Retry</button></div>';
      }
    }
  }
  function changed() {
    if (!timer) timer = setTimeout(() => { timer = null; refresh(); }, 1400);
  }
  function show() {
    if (biz === UI.company && rows.length) draw();
    else view.textContent = "Loading documents…";
    refresh();
  }
  view.addEventListener("click", e => {
    const b = e.target.closest("button");
    if (!b) return;
    if (b.dataset.document) open(b.dataset.document);
    else if (b.dataset.docgroup !== undefined) {
      group = b.dataset.docgroup; draw();
      $(`[data-docgroup="${group}"]`,view)?.focus();
    } else if (b.hasAttribute("data-docretry")) refresh();
  });

  // Local line fingerprints keep the previous document's contents out of browser storage.
  function changes(d) {
    const k = "wf.read." + JSON.stringify([d.biz,d.path]);
    const lines = d.text.split(/\r?\n/).map(x => x.trim()).filter(Boolean);
    const hashes = lines.map(line => {
      let h = 0;
      for (let i = 0; i < line.length; i++) h = (Math.imul(31,h) + line.charCodeAt(i)) | 0;
      return h;
    });
    let prev;
    try {
      prev = JSON.parse(localStorage.getItem(k));
      localStorage.setItem(k, JSON.stringify({version:d.version, hashes}));
    } catch { return ""; }
    if (!prev || prev.version === d.version || !Array.isArray(prev.hashes)) return "";
    const counts = new Map();
    for (const h of prev.hashes) counts.set(h,(counts.get(h)||0)+1);
    const added = lines.filter((line,i) => {
      const h = hashes[i];
      if (!counts.get(h)) return true;
      counts.set(h,counts.get(h)-1); return false;
    });
    const removed = [...counts.values()].reduce((a,b) => a+b,0);
    return `<details class="docDelta" open><summary>What changed since you last read it</summary>
      ${added.length || removed ? `<p>New or revised lines: ${added.length} · Removed or replaced: ${removed}</p>` : "<p>The file was updated.</p>"}
      ${added.slice(0,4).map(s => `<p>+ ${esc(s.slice(0,220))}${s.length>220?"…":""}</p>`).join("")}</details>`;
  }
  function remember() {
    const input = $("textarea",dialog);
    if (current && input) drafts.set(key(current), {text:input.value, quote:selection});
  }
  function selectQuote(s) {
    selection = s;
    const quote = $(".docQuote",dialog);
    if (!quote) return;
    quote.hidden = !s; $("span",quote).textContent = s;
    if (s) $("textarea",dialog).focus();
  }
  function render(d) {
    current = d;
    const i = order.findIndex(x => x.path === d.path);
    const draft = drafts.get(key(d));
    const pdf = /\.pdf$/i.test(d.path);
    const unavailable = pdf && !d.text;
    dialog.innerHTML = `<header class="docTop"><button class="btn small" data-close-doc>Close</button>
      <span>${esc(d.group)} · ${i+1} of ${order.length}</span>
      <button class="btn small" data-step="-1" ${i<=0?"disabled":""}>Previous</button>
      <button class="btn small" data-step="1" ${i+1>=order.length?"disabled":""}>Next</button></header>
      <div class="docScroll"><div class="docPaper">
      <div class="docBy">${tag(d)} ${esc(d.author)} · ${date(d.ts)}</div>
      <h2>${esc(d.title)}</h2><div class="docPath">${esc(d.path)} · <a href="${esc(co("/api/file/download?path="+encodeURIComponent(d.path),d.biz))}" download>Download</a></div>
      ${changes(d)}
      ${d.question && !d.held ? `<details class="docDecision"><summary>Original question</summary><p>${esc(d.question)}</p></details>` : ""}
      <div class="docText"></div>
      ${d.history.length ? `<section class="docHistory"><h3>Review history</h3>${d.history.map(e=>`<small>${date(e.ts)}</small><p>${esc(e.text)}</p>`).join("")}</section>` : ""}
      </div></div>
      ${d.older ? '<div class="docTools">Older version · Read only</div>' : `<div class="docTools">
        <div class="docQuote" hidden><span></span> <button class="linkbtn" data-clearquote>Remove quote</button></div>
        <div class="docActions">
        <textarea rows="1" maxlength="1900" data-draft="doc|${esc(key(d))}" aria-label="Review note" placeholder="Write a comment or describe a change"></textarea>
        <button class="btn small" data-quote hidden>Quote selection</button>
        <button class="btn small" data-review-doc="comment">Comment</button>
        ${d.held ? '<span>Paused. You can decide this when you resume.</span>' : d.card_only ? '<button class="btn primary small" data-card>Review on card</button>' : `<button class="btn small" data-review-doc="change">Ask for a change</button>
        ${d.state==="Approved" || unavailable ? "" : '<button class="btn primary small" data-review-doc="approve">Approve</button>'}`}
        </div><div role="status"></div></div>`}`;
    const box = $(".docText",dialog);
    if (unavailable) box.textContent = "Text preview unavailable for this PDF. Download it to read the original.";
    else {
      const images = Object.fromEntries(Object.entries(d.images).map(([p,v])=>[p,imgUrl(p,d.biz)+"&v="+encodeURIComponent(v)]));
      renderDocumentContent(box,{...d,images});
    }
    if (draft && $("textarea",dialog)) $("textarea",dialog).value=draft.text;
    selectQuote(draft?.quote || "");
    $("[data-close-doc]",dialog).focus({preventScroll:true});
  }

  async function open(path, company=UI.company, list) {
    remember(); current = null;
    const n = ++page;
    if (!dialog.open) dialog.showModal();
    dialog.innerHTML = '<div class="docTools"><button class="btn" data-close-doc>Close</button> Loading document…</div>';
    try {
      const d = await api("GET","/api/documents/read?path="+encodeURIComponent(path),null,company);
      if (page !== n || !dialog.open) return;
      order = list || (company === biz ? rows.filter(x => x.older === d.older && (!group || group === x.group)) : []);
      if (!order.some(x=>x.path===path)) order = [d];
      render({...d,biz:company});
    } catch (err) {
      if (page === n) dialog.innerHTML = `<div class="docTools"><button class="btn" data-close-doc>Close</button> ${esc(err.message)}</div>`;
    }
  }
  async function link(a) {
    const path = a.dataset.fp, company = a.dataset.fpco || UI.company;
    const file = list => list.find(x=>x.path.toLowerCase()===path.toLowerCase());
    if (company === biz && file(rows)) return open(file(rows).path,company);
    if (/\.(md|markdown|txt|rst|html?|pdf|png|jpe?g|gif|webp|bmp)$/i.test(path)) {
      try {
        const list = (await api("GET","/api/documents",null,company)).documents;
        if (file(list)) return open(file(list).path,company,list.filter(x=>x.older===file(list).older));
      } catch {}
    }
    if (dialog.open) dialog.close();
    if (a.isConnected) openFileMenu(a);
  }
  function notice(n) {
    if (n.company && n.company !== biz) return false;
    const found = rows.filter(d => (d.qid && d.qid === n.target && !d.card_only) ||
      (n.kind !== "question" && String(n.text).includes(d.path)));
    if (found.length !== 1) return false;
    open(found[0].path); return true;
  }
  let picked = "";
  document.addEventListener("selectionchange", () => {
    if (!current || !dialog.open) return;
    const s = window.getSelection(), b = $("[data-quote]",dialog);
    if (!b) return;
    const host = $(".docText",dialog);
    picked = s && host.contains(s.anchorNode) && host.contains(s.focusNode) ? s.toString().trim() : "";
    b.hidden = !picked;
  });
  dialog.addEventListener("mousedown",e=>{ if (e.target.closest("[data-quote]")) e.preventDefault(); });
  dialog.addEventListener("close", () => { if (!dialog.open) { remember(); current = null; page++; } });
  dialog.addEventListener("click", async e => {
    const b = e.target.closest("button");
    if (!b) return;
    const d = current;
    if (b.hasAttribute("data-close-doc")) return dialog.close();
    if (!d) return;
    if (b.dataset.step) return open(order[order.findIndex(x=>x.path===d.path)+Number(b.dataset.step)].path,d.biz,order);
    if (b.hasAttribute("data-card")) {
      dialog.close();
      openHit({kind:"question", id:d.qid, company_id:d.biz});
      setTimeout(()=>document.querySelector(`#qpList [data-qid="${CSS.escape(d.qid)}"]`)?.scrollIntoView({block:"start"}),50);
      return;
    }
    if (b.hasAttribute("data-clearquote")) return selectQuote("");
    if (b.hasAttribute("data-quote")) return selectQuote(picked);
    const action = b.dataset.reviewDoc;
    if (!action) return;
    const input = $("textarea",dialog), status = $("[role=status]",dialog), note = input.value.trim();
    if (action !== "approve" && !note) {
      status.textContent = "Write a note first."; input.focus(); return;
    }
    if (action === "approve" && (note || selection)) {
      status.textContent = "Send or clear your note before approving."; return;
    }
    if (action === "approve" && !confirm("Approve " + d.title + "?" + (d.roadmap ? " The team can begin work on this roadmap." : ""))) return;
    remember();
    const controls = dialog.querySelectorAll(".docTools button, textarea");
    controls.forEach(x=>x.disabled=true);
    status.textContent = "Saving…";
    try {
      await post("/api/documents/review",{action,note,quote:selection,path:d.path,version:d.version,qid:d.qid||""},d.biz);
      drafts.delete(key(d)); Drafts.clear("doc|" + key(d));
      refresh();
      if (d === current && dialog.open) {
        current = null;
        await open(d.path,d.biz,order);
        const done = $("[role=status]",dialog);
        if (done && current?.path === d.path) done.textContent = {approve:"Approved", change:"Change requested",comment:"Comment sent"}[action];
      }
    } catch (err) {
      status.textContent = err.message;
      controls.forEach(x=>x.disabled=false);
    }
  });
  window.wfDocuments = {open, show, refresh, changed, link, notice};
  if (UI.ready) refresh();
})();
