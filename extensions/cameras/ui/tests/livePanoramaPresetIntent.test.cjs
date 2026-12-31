const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

const source = ts.createSourceFile('LivePanoramaView.tsx', fs.readFileSync(path.join(__dirname,
  '../src/live/LivePanoramaView.tsx'), 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
let declaration;
function visit(node) {
  if (ts.isFunctionDeclaration(node) && node.name?.text === 'click') declaration = node;
  ts.forEachChild(node, visit);
}
visit(source);
const code = ts.transpileModule(declaration.getText(source), {
  compilerOptions: { target: ts.ScriptTarget.ES2022 },
}).outputText;

test('navigation dispatches without browser alignment or video; physical safety blocks still apply', () => {
  const sent = [], errors = [];
  const context = vm.createContext({
    stateRef: { current: { can_control: true, blocked: false, moving: false } },
    connected: true, width: 64, height: 32, aligned: false,
    mask: { current: { data: new Uint8Array(64 * 32 * 4).fill(255) } },
    armed: false, visibleRef: { current: true }, document: { visibilityState: "visible" },
    performance: { now: () => 100 },
    setError: value => errors.push(value), setMarker() {}, dispatchIntent: value => sent.push(value),
  });
  vm.runInContext(code, context);
  context.click({ x: 32, y: 16 });
  assert.equal(sent.length, 0, 'navigation is local by default');
  context.armed = true;
  context.visibleRef.current = false;
  context.click({ x: 32, y: 16 });
  assert.equal(sent.length, 0, 'a hidden panel cannot move a camera');
  context.visibleRef.current = true;
  context.click({ x: 32, y: 16 });
  assert.equal(sent.length, 1);
  context.connected = false;
  context.click({ x: 32, y: 16 }, { id: 'preset', revision: 3 });
  assert.equal(sent.length, 2);
  assert.equal(sent[1].point_id, 'preset');
  assert.equal(sent[1].point_revision, 3);
  let trial;
  context.click({ x: 96, y: 8 }, undefined, target => { trial = target; });
  assert.equal(sent.length, 2);
  assert.deepEqual([trial.x, trial.y], [.5, .25]);
  context.stateRef.current.blocked = true;
  context.click({ x: 32, y: 16 }, { id: 'preset', revision: 3 });
  assert.equal(sent.length, 2);
  assert.equal(errors.at(-1), 'physical_requalification');
});
