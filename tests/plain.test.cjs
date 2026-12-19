const test = require("node:test");
const assert = require("node:assert/strict");
const { describe } = require("../static/plain.js");
const state = {agents:{ag_sample:{name:"Jamie"}}, tasks:{tk_work:{title:"Draft a menu"}}, directives:{dr_abc:{text:"Prepare lunch"}}};
test("Readable titles replace internal references", () => {
  const line = describe("ag_sample finished tk_work for dr_abc", state);
  assert.match(line, /Jamie finished Draft a menu for Prepare lunch/);
  assert.doesNotMatch(describe("ag_old opened tk_unknown",state),/ag_|tk_/);
});
test("Technical activities show a purpose instead of raw input", () => {
  assert.match(describe('read_file {"path":"docs/menu.md"}',state,"tool"), /Read.*menu.md/);
  assert.doesNotMatch(describe('run_command({"command":"python -c test"})',state,"tool"),/run_command|python/);
  assert.doesNotMatch(describe('{"data":"hidden"}',state,"result"),/hidden/);
  assert.equal(describe("Please finish the lunch menu.",state),"Please finish the lunch menu.");
});
test("Codes next to a name or title are left out", () => {
  assert.equal(describe('Question q_a1b2 from CEO (CEO): Plan for "Spring box" (dr_11c2): ready?', state), 'Question from CEO: Plan for "Spring box": ready?');
  assert.equal(describe("Question q_a1b2 from Jamie (Baker): Salt (or sugar)?", state), "Question from Jamie (Baker): Salt (or sugar)?");
});
test("Only a known model level is swapped for its model", () => {
  const st = {...state, config:{tiers:{standard:{model:"Sample model"}}}};
  assert.match(describe("Now on tier: standard", st), /Sample model/);
  assert.equal(describe("Move the cakes to the next tier up", st), "Move the cakes to the next tier up");
});
