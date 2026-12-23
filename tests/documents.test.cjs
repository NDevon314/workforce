const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const source = fs.readFileSync(require.resolve("../static/documents.js"), "utf8");

async function setup() {
  const listeners = {};
  const dialog = {
    setAttribute() {},
    addEventListener(type, fn) { listeners[type] = fn; },
    showModal() { this.open = true; },
    close() { this.open = false; listeners.close(); },
    querySelectorAll: () => [],
    set innerHTML(html) { this.input = html.includes("<textarea") ? { value: "" } : null; }
  };
  const view = { dataset: {}, addEventListener() {}, replaceChildren() {} };
  const window = {};
  const reads = [];
  const doc = { path: "plan.md", qid: "linked", version: "v1", history: [], images: {}, text: "Plan" };
  const status = {};
  vm.runInNewContext(source, {
    window, UI: { company: "one" },
    document: { createElement: () => dialog, body: { append() {} }, querySelectorAll: () => [], addEventListener() {} },
    $: selector => {
      if (selector === "#view-documents") return view;
      if (selector === "textarea") return dialog.input;
      if (selector === "[role=status]") return status;
      return { focus() {} };
    },
    esc: String, co: String, renderDocumentContent() {},
    api: async (_, url) => {
      if (url === "/api/documents") return { documents: [doc] };
      const path = new URL(url, "http://localhost").searchParams.get("path");
      reads.push(path);
      return { ...doc, path };
    },
    post: async () => { throw Error("Reopen it before deciding"); }
  });
  const docs = window.wfDocuments;
  await docs.refresh();
  return { docs, dialog, doc, reads, listeners, status };
}

test("only a linked question opens a document, even when another question names it", async () => {
  const { docs, reads, doc } = await setup();
  const notice = { company: "one", kind: "question", text: "Choose a format for plan.md" };
  assert.equal(docs.notice({ ...notice, target: "choices" }), false);
  assert.deepEqual(reads, []);
  assert.equal(docs.notice({ ...notice, target: "linked", text: "Review" }), true);
  doc.card_only = true;
  assert.equal(docs.notice({ ...notice, target: "linked" }), false);
  assert.equal(docs.notice({ ...notice, kind: "report" }), true);
  assert.deepEqual(reads, ["plan.md", "plan.md"]);
});

test("a stale review note survives reopening only for the same business and path", async () => {
  const { docs, dialog, doc, listeners, status } = await setup();
  await docs.open(doc.path);
  dialog.input.value = "Check the totals";
  doc.version = "v2";
  const button = { dataset: { reviewDoc: "comment" }, hasAttribute: () => false };
  await listeners.click({ target: { closest: () => button } });
  assert.match(status.textContent, /Reopen/);
  dialog.close();
  await docs.open(doc.path, "two");
  assert.equal(dialog.input.value, "");
  await docs.open("other.md");
  assert.equal(dialog.input.value, "");
  await docs.open(doc.path);
  assert.equal(dialog.input.value, "Check the totals");
});
