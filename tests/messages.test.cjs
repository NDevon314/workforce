const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const source = fs.readFileSync(require.resolve("../static/chat.js"), "utf8");
const tick = () => new Promise(resolve => setImmediate(resolve));
const message = ts => ({ id: "m" + ts, by: "agent", text: "reply", ts });
const historyData = (msgs = [], read = 0) => ({
  agent_id: "a", msgs, read, last: msgs.at(-1),
  unread: msgs.filter(m => m.by === "agent" && m.ts > read).length
});

// Only model the DOM used by chat.js. Each row occupies 80px in a two-row viewport.
class Element {
  dataset = {};
  style = {};
  classList = { add() {}, remove() {}, contains: () => false };
  children = [];
  listeners = {};
  clientHeight = 160;
  top = 0;
  value = "";
  addEventListener(type, fn) { this.listeners[type] = fn; }
  focus() {}
  set innerHTML(html) { this.html = html; this.children = []; }
  get innerHTML() { return this.html; }
  get scrollHeight() { return this.children.length * 80; }
  get scrollTop() { return this.top; }
  set scrollTop(y) { this.top = Math.max(0, Math.min(y, this.scrollHeight - this.clientHeight)); }
  querySelector(selector) { return this.children.find(el => selector === '[data-mid="' + el.dataset.mid + '"]'); }
  insertBefore(el, next) {
    this.children.splice(next ? this.children.indexOf(next) : this.children.length, 0, el);
    el.getBoundingClientRect = () => ({ top: this.children.indexOf(el) * 80 - this.scrollTop });
  }
  getBoundingClientRect() { return { top: 0 }; }
}

async function setup() {
  const nodes = {}, $ = selector => nodes[selector] ??= new Element();
  $("#qpanel").hidden = true;
  const UI = { company: "one", view: "messages" };
  const gets = [], sends = [], reads = [];
  function request(queue, url, biz) {
    const pending = Promise.withResolvers();
    queue.push({ ...pending, url, biz });
    return pending.promise;
  }
  const window = new Element();
  vm.runInNewContext(source, {
    window, $, UI, S: { agents: { a: { id: "a", name: "A" }, b: { id: "b", name: "B" } } },
    document: Object.assign(new Element(), { createElement: () => new Element(), hasFocus: () => true }),
    Drafts: { pass() {}, clear() {} }, MutationObserver: class { observe() {} }, CSS: { escape: String },
    render() {}, alive: Boolean, titled: () => true, isPhone: () => false,
    esc: String, md: String, selecting: () => false, clock: () => "10:00",
    api: (_, url, body, biz) => url === "/api/chats" ? { chats: [] } : request(gets, url, biz),
    post: (url, body, biz) => {
      if (!url.endsWith("/read")) return request(sends, url, biz);
      reads.push(body.ts);
      return Promise.resolve();
    }
  });
  const chat = window.wfChat;
  await chat.snapshot();
  chat.open("a");
  return {
    $, chat, UI, gets, sends, reads, body: $(".mbody"), box: $("textarea"), button: $("form button"),
    send() { $("form").listeners.submit({ preventDefault() {} }); },
    click(selector) { $("#view-messages").listeners.click({ target: { closest: s => s === selector }, stopPropagation() {} }); }
  };
}

for (const hidden of [false, true]) {
  test("backlog opens at first unread, counts live replies and waits for uncover, hidden=" + hidden, async () => {
    const { $, chat, UI, gets, reads, body, click } = await setup();
    if (hidden) UI.view = "other";
    gets.shift().resolve(historyData([1, 2, 3, 4].map(message), 1));
    await tick();
    UI.view = "messages";
    chat.show();
    assert.equal(body.children[1].textContent, "First unread");
    assert.equal(body.scrollTop, 72);
    assert.equal($(".mnew").textContent, "3 new messages ↓");
    chat.event({ type: "chat", data: { ...historyData([message(5)], 1), unread: 4 } });
    assert.equal(body.scrollTop, 72);
    assert.equal($(".mnew").textContent, "4 new messages ↓");
    body.scrollTop = body.scrollHeight - body.clientHeight - 20;
    body.listeners.scroll();
    assert.equal($(".mnew").hidden, false);
    $("#qpanel").hidden = false;
    click(".mnew");
    assert.deepEqual(reads, []);
    $("#qpanel").hidden = true;
    chat.show();
    body.listeners.scroll();
    assert.deepEqual(reads, [5]);
    assert.equal($(".mnew").hidden, true);
  });
}

test("pending sends are independent per person and business, with failed drafts intact", async () => {
  const { chat, UI, sends, send, box, button, body } = await setup();
  box.value = "original";
  send();
  send();
  assert.equal(sends.length, 1);
  assert.equal(button.textContent, "Sending…");
  chat.open("b");
  assert.equal(button.disabled, false);
  chat.open("a");
  assert.equal(button.disabled, true);
  UI.company = "two";
  await chat.snapshot();
  chat.open("a");
  assert.equal(button.disabled, false);
  box.value = "second";
  send();
  assert.deepEqual(sends.map(s => s.biz), ["one", "two"]);
  sends[0].resolve({ ...message(1), by: "boss" });
  await tick();
  assert.equal(body.children.length, 0);
  assert.equal(button.disabled, true);
  sends[1].reject(Error("offline"));
  await tick();
  assert.equal(button.disabled, false);
  assert.equal(box.value, "second");
});

test("a delayed send respects a newer draft and the current reading position", async () => {
  const { gets, sends, send, body, box } = await setup();
  gets.shift().resolve(historyData([1, 2, 3, 4].map(message), 4));
  await tick();
  box.value = "sent";
  send();
  box.value = "next";
  body.scrollTop = 20;
  body.listeners.scroll();
  sends.shift().resolve({ ...message(5), by: "boss" });
  await tick();
  assert.equal(body.scrollTop, 20);
  assert.equal(box.value, "next");
});

test("failed refresh and repeated retry preserve history and draft", async () => {
  const { $, gets, chat, body, box, click } = await setup();
  const state = $(".mstate");
  gets.shift().resolve(historyData([message(1)], 1));
  await tick();
  box.value = "draft";
  chat.open("a");
  for (let i = 0; i < 2; i++) {
    gets.shift().reject(Error("offline"));
    await tick();
    assert.match(state.innerHTML, /Couldn't load messages.*data-mretry>Retry/);
    assert.equal(body.children.length, 1);
    click("[data-mretry]");
    chat.show();
    assert.match(state.innerHTML, /data-mretry disabled/);
  }
  gets.shift().resolve(historyData([message(1), message(2)], 2));
  await tick();
  assert.equal(state.innerHTML, "");
  assert.equal(box.value, "draft");
  assert.equal(body.children.length, 2);
});

test("a summary alone cannot mark a missing reply read after a failed refresh", async () => {
  const { gets, chat, reads, click } = await setup();
  gets.shift().resolve(historyData([message(1)], 1));
  await tick();
  const updated = historyData([message(1), message(2)], 1);
  chat.event({ type: "chat", data: { ...updated, msgs: [] } });
  chat.open("a");
  gets.shift().reject(Error("offline"));
  await tick();
  chat.show();
  assert.deepEqual(reads, []);
  click("[data-mretry]");
  gets.shift().resolve(updated);
  await tick();
  chat.show();
  assert.deepEqual(reads, [2]);
});

test("sending from history jumps down and follows the sent message", async () => {
  const { gets, sends, send, body, box } = await setup();
  gets.shift().resolve(historyData([1, 2, 3, 4].map(message), 4));
  await tick();
  body.scrollTop = 20;
  body.listeners.scroll();
  box.value = "sent";
  send();
  assert.equal(body.scrollTop, 160);
  sends.shift().resolve({ ...message(5), by: "boss" });
  await tick();
  assert.equal(body.scrollTop, 240);
});

for (const gap of [4, 5]) {
  test("live reply with " + gap + "px remaining below viewport", async () => {
    const { chat, gets, body } = await setup();
    gets.shift().resolve(historyData([1, 2, 3, 4].map(message), 4));
    await tick();
    body.scrollTop = 160 - gap;
    body.listeners.scroll();
    chat.event({ type: "chat", data: historyData([message(5)], 4) });
    assert.equal(body.children.length, 5);
    assert.equal(body.scrollTop, gap === 4 ? 240 : 155);
  });
}
