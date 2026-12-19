const test = require("node:test");
const assert = require("node:assert/strict");
const source = require("node:fs").readFileSync("static/app.js", "utf8");
const start = source.indexOf("function workFinished(");
const { workFinished, resolvedStall } = new Function(source.slice(start, source.indexOf("function renderFeed()", start)) +
  "return { workFinished, resolvedStall };")();

const state = { directives: { d: { status: "closed" } }, agents: { a: { status: "idle" } }, questions: {}, tasks: {} };
test("finished requires previous work, no open work and an unpaused team", () => {
  assert.ok(workFinished(state, false));
  assert.ok(!workFinished(state, true));
  assert.ok(!workFinished({ ...state, directives: {} }, false));
  for (const [key, status] of [["directives","open"], ["questions","open"], ["tasks","pending"], ["tasks","blocked"], ["agents","thinking"]]) {
    assert.ok(!workFinished({ ...state, [key]: { a: { status } } }, false));
  }
});
test("only resolved staff stall alerts lose urgency", () => {
  const alert = { kind: "alert", text: "ALERT: Taylor (a, Designer, tier 2) looks stuck: Waiting." };
  assert.ok(resolvedStall(alert, state.agents));
  assert.ok(!resolvedStall(alert, { a: { stuck: true } }));
  const plain = { kind: "alert", stuck_id: "a", text: "Designer looks stuck: nothing is moving." };
  assert.ok(resolvedStall(plain, state.agents) && !resolvedStall(plain, { a: { stuck: true } }));
  assert.ok(!resolvedStall(alert, {}));
  assert.ok(!resolvedStall({ kind: "alert", text: "Budget reached" }, state.agents));
});
