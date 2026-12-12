const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const vm = require("node:vm");

function environment() {
  const scripts = [];
  const calls = { init: 0, factory: 0 };
  const module = {
    init: async () => { calls.init++; },
    get: async () => () => { calls.factory++; return { activate() {} }; },
  };
  const context = {
    exports: {},
    require: () => ({ resolveToposyncUrl: url => "/ingress/" + url }),
    __webpack_init_sharing__: async () => {},
    __webpack_share_scopes__: { default: {} },
    window: { sample: module },
    document: {
      createElement: () => ({ remove() { this.removed = true; } }),
      head: { appendChild(script) { scripts.push(script); } },
    },
  };
  const source = fs.readFileSync(path.join(__dirname, "../src/util/moduleFederation.ts"), "utf8");
  vm.runInNewContext(ts.transpile(source, { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS }), context);
  const load = (url = "remote.js") => context.exports.loadRemoteActivate(url, "sample", "./activate");
  return { scripts, load, calls, module, context };
}

const nextTurn = () => new Promise(resolve => setImmediate(resolve));

test("concurrent requests share transport, retry once after failure and retain successful initialization", async () => {
  const { scripts, load, calls } = environment();
  const first = Promise.allSettled([load(), load()]);
  await nextTurn();
  assert.equal(scripts.length, 1);
  assert.equal(scripts[0].src, "/ingress/remote.js");
  scripts[0].onerror();
  assert.deepEqual((await first).map(item => item.status), ["rejected", "rejected"]);
  assert.equal(scripts[0].removed, true);
  const retry = Promise.all([load(), load()]);
  await nextTurn();
  assert.equal(scripts.length, 2);
  scripts[1].onload();
  const [firstActivate, otherActivate] = await retry;
  assert.equal(firstActivate, otherActivate);
  assert.equal(firstActivate, await load());
  assert.deepEqual(calls, { init: 1, factory: 1 });
  assert.equal(scripts.length, 2);
});

test("a real initialization error rejects all waiters before the factory runs", async () => {
  const { scripts, load, calls, module } = environment();
  const failure = new Error("init rejected");
  module.init = async () => { calls.init++; throw failure; };
  const attempts = Promise.allSettled([load(), load()]);
  await nextTurn();
  scripts[0].onload();
  for (const item of await attempts) assert.equal(item.reason, failure);
  assert.deepEqual(calls, { init: 1, factory: 0 });
});

test("initialization belongs to the container and share scope, independent of the script name", async () => {
  const { scripts, load, calls, context, module } = environment();
  const pair = Promise.all([load(), load("alias.js")]);
  await nextTurn();
  scripts.forEach(item => item.onload());
  await pair;
  assert.deepEqual(calls, { init: 1, factory: 1 });
  context.__webpack_share_scopes__.default = {};
  await load();
  assert.deepEqual(calls, { init: 2, factory: 2 });
  context.window.sample = { ...module };
  await load();
  assert.deepEqual(calls, { init: 3, factory: 3 });
});
