/* Owner documents. The Markdown source never supplies an img URL. Only the
   workspace images included with this document can be displayed. */
(() => {
  function imageSource(raw, path, images) {
    let ref = raw.trim().replace(/\s+"[^"]*"$/, "").replace(/^<(.*)>$/, "$1");
    try { ref = decodeURIComponent(ref); } catch { return ""; }
    ref = ref.replaceAll("\\", "/");
    if (/^(?:\/\/|[a-z][\w+.-]*:)/i.test(ref)) return "";
    const folder = path.slice(0, path.lastIndexOf("/") + 1);
    for (const name of ref.startsWith("/") ? [ref.slice(1)] : [folder + ref, ref]) {
      const parts = [];
      for (const part of name.split("/")) {
        if (!part || part === ".") continue;
        if (part === "..") { if (!parts.length) return ""; parts.pop(); }
        else parts.push(part);
      }
      const key = parts.join("/");
      if (!Object.hasOwn(images, key) || !images[key]) continue;
      try {
        const url = new URL(images[key], location.href);
        if (url.origin === location.origin && /^https?:$/.test(url.protocol)) return url.href;
      } catch { /* broken local reference */ }
    }
    return "";
  }

  function append(parent, tag, text) {
    const el = document.createElement(tag);
    if (text !== undefined) el.textContent = text;
    parent.append(el);
    return el;
  }

  function cells(line) {
    return line.trim().replace(/^\||(?<!\\)\|$/g, "").split(/(?<!\\)\|/).map(s => s.trim().replaceAll("\\|", "|"));
  }

  window.renderDocumentContent = (container, { text = "", path = "", images = {}, title = "" }) => {
    const article = document.createElement("article");
    article.className = "doc-content";
    const headings = [];
    const lines = text.replace(/\r\n?/g, "\n").split("\n");

    function picture(el, ref, label) {
      const src = imageSource(ref, path, images);
      if (!src) {
        append(el, "span", label ? "Image unavailable (" + label + ")" : "Image unavailable").className = "doc-missing";
        return;
      }
      const img = append(el, "img");
      img.alt = label || baseName(ref);
      img.loading = "lazy";
      img.addEventListener("error", () => img.replaceWith(document.createTextNode("Image unavailable (" + img.alt + ")")), { once: true });
      img.src = src;
    }

    function inline(el, line) {
      // Use Workforce's escaping and workspace links for ordinary prose. Keep
      // code literal, even when it contains picture syntax or an HTML tag.
      let start = 0;
      const prose = s => { if (s) el.insertAdjacentHTML("beforeend", mdInline(s)); };
      for (const m of line.matchAll(/`([^`]+)`|!\[([^\[\]]*)\]\(([^)]+)\)/g)) {
        prose(line.slice(start, m.index));
        if (m[1] !== undefined) append(el, "code", m[1]);
        else picture(el, m[3], m[2]);
        start = m.index + m[0].length;
      }
      prose(line.slice(start));
    }

    if (!text && path) picture(article, "/" + encodeURIComponent(path), baseName(path));
    let paragraph, list;
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i].trim(), next = (lines[i + 1] || "").trim();
      const item = line.match(/^(?:[-*+•]|(\d{1,9})[.)])\s+(.+)$/);
      if (!item) list = null;
      const previous = paragraph;
      paragraph = null;
      if (!line) continue;
      const fence = line.match(/^(`{3,}|~{3,})/);
      if (fence) {
        const code = [], end = new RegExp("^" + fence[1][0] + "{" + fence[1].length + ",}$");
        while (++i < lines.length && !end.test(lines[i].trim())) code.push(lines[i]);
        append(append(article, "pre"), "code", code.join("\n"));
        continue;
      }
      const h = line.match(/^(#{1,6})\s+(.+)$/);
      if (h || (!item && /^(?:={3,}|-{3,})$/.test(next))) {
        const level = h ? h[1].length : next.startsWith("=") ? 1 : 2;
        const heading = append(article, "h" + level);
        inline(heading, h ? h[2].replace(/\s+#+$/, "") : line);
        if (!h) i++;
        headings.push(heading);
        continue;
      }
      if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(line)) { append(article, "hr"); continue; }
      if (line.includes("|") && next.includes("|") && cells(next).every(s => /^:?-+:?$/.test(s))) {
        const wrap = append(article, "div");
        wrap.className = "doc-table";
        wrap.tabIndex = 0;
        wrap.setAttribute("role", "region");
        wrap.setAttribute("aria-label", "Table");
        const table = append(wrap, "table"), head = append(append(table, "thead"), "tr");
        for (const s of cells(line)) {
          const th = append(head, "th");
          th.scope = "col";
          inline(th, s);
        }
        const body = append(table, "tbody");
        i++;
        while (lines[i + 1]?.includes("|")) {
          const row = append(body, "tr");
          for (const s of cells(lines[++i])) inline(append(row, "td"), s);
        }
      } else if (item) {
        const type = item[1] ? "ol" : "ul";
        if (list?.localName !== type) {
          list = append(article, type);
          if (item[1]) list.start = Number(item[1]);
        }
        inline(append(list, "li"), item[2]);
      } else if (line.startsWith(">")) {
        inline(append(article, "blockquote"), line.slice(1).trim());
      } else {
        paragraph = previous || append(article, "p");
        if (previous) append(paragraph, "br");
        inline(paragraph, line);
      }
    }

    // Exclude the repeated reader title before building the contents links.
    const first = headings[0];
    if (title && first === article.firstElementChild && first?.matches("h1,h2") &&
        first.textContent.trim() === title.trim() && !first.querySelector("img,a")) {
      first.remove();
      headings.shift();
    }
    if (headings.length >= 4 || (headings.length > 1 && text.length > 1800)) {
      const toc = document.createElement("details");
      toc.className = "doc-toc";
      append(toc, "summary", "Contents");
      for (const heading of headings) {
        const jump = append(toc, "button", heading.textContent || "Section");
        jump.type = "button";
        jump.className = heading.matches("h1,h2") ? "" : "sub";
        jump.addEventListener("click", () => {
          heading.tabIndex = -1;
          heading.focus({ preventScroll: true });
          heading.scrollIntoView({ block: "start" });
        });
      }
      article.prepend(toc);
    }
    container.replaceChildren(article);
  };
})();
