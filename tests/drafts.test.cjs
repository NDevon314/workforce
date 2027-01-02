// drafts.js against a server that answers late: what was typed, sent or emptied meanwhile is newer than its answer.
const test = require("node:test"), assert = require("node:assert"), vm = require("node:vm"), fs = require("node:fs"), path = require("node:path");
const code = fs.readFileSync(path.join(__dirname, "../static/drafts.js"), "utf8") + "\nglobalThis.Drafts = Drafts;";

function setup(boxes = []) {
  let answer;
  const sent = [], on = {};
  const listen = (name, f) => (on[name] = on[name] || []).push(f);
  const ctx = { document: { querySelectorAll: () => boxes, addEventListener: listen, hidden: false }, window: { addEventListener: listen },
    Event: class {}, setInterval() {}, setTimeout: (f) => { setImmediate(f); return 1; }, clearTimeout() {}, console,
    fetch: async (url, o) => {
      if (o.method === "POST") { sent.push(JSON.parse(o.body).set); return { ok: true }; }
      return new Promise((go) => { answer = (drafts) => go({ ok: true, json: async () => ({ drafts }) }); });
    } };
  vm.runInNewContext(code, ctx);
  const settle = async () => { for (let i = 0; i < 12; i++) await new Promise(setImmediate); };
  return { D: ctx.Drafts, sent, settle, answer: async (d) => { answer(d); await settle(); }, type: (el) => on.input.forEach((f) => f({ target: el })) };
}
const box = (key, value = "") => ({ dataset: { draft: key }, value, type: "textarea", matches: () => true, dispatchEvent() {} });

test("sent or emptied before the first answer stays gone, here and on the server", async () => {
  const t = setup();
  t.D.put("manager", "new"); t.D.clear("manager"); t.D.clear("request");
  await t.answer({ manager: "already sent", request: "also sent", other: "kept" });
  assert.equal(t.D.get("manager"), undefined);
  assert.equal(t.D.get("request"), undefined);
  assert.equal(t.D.get("other"), "kept");
  const all = Object.assign({}, ...t.sent);
  assert.equal(all.manager, null);
  assert.equal(all.request, null);
});

test("typed before the first answer wins over what was saved", async () => {
  const el = box("request", "newer"), t = setup([el]);
  t.type(el);
  await t.answer({ request: "older" });
  assert.equal(el.value, "newer");
  assert.equal(t.D.get("request"), "newer");
});

test("an empty box is filled, a sent one isn't filled again, and another key never gets its text", async () => {
  const boxes = [box("q|shop|one|own"), box("q|shop|two|own")], t = setup(boxes);
  await t.answer({ "q|shop|one|own": "The brass one" });
  assert.deepEqual(boxes.map((b) => b.value), ["The brass one", ""]);
  boxes[0].value = ""; t.D.pass();
  boxes[0] = box("q|shop|one|own"); t.D.pass(); await t.settle();
  assert.equal(boxes[0].value, "");
  assert.equal(Object.assign({}, ...t.sent)["q|shop|one|own"], null);
});
