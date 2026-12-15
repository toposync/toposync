const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

const read = file => fs.readFileSync(path.resolve(__dirname, "..", file), "utf8");
const code = ts.transpileModule(read("src/util/agentAccess.ts"), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText;

const requestId = "01234567-89ab-4cde-8fab-cdef01234567";
const kitId = "0123456789ab4cde8fabcdef01234567";
const settings = {
  label: "Reader", base_url: "https://home.test/toposync", ttl_days: 30,
  images: false, sensitive: false, request_id: requestId,
};
const agent = {
  id: kitId, label: settings.label, images: false, sensitive: false, created_at: 1, expires_at: 10, last_used_at: null,
};
const attachment = {
  format: "toposync-agent/v1", id: kitId, token: "dummy", expires_at: 1234,
  base_url: settings.base_url, catalog_url: settings.base_url + "/api/catalog",
  authentication: { header: "Authorization", scheme: "Bearer" },
  scopes: ["read"], instructions: ["Read the catalog."],
};

function harness({
  base = "/toposync", pathname = "/toposync/settings/access", status = 200, failClick = false,
  crypto, header = kitId, contentType = "application/json; charset=utf-8", body, afterBlob,
} = {}) {
  const requests = [], downloads = [], released = [];
  const context = {
    module: { exports: {} }, exports: {}, crypto,
    window: {
      __TOPOSYNC_PUBLIC_BASE_PATH__: base,
      location: { origin: "https://home.test", pathname },
      setTimeout: handler => handler(),
    },
    document: {
      createElement: () => ({ click() {
        if (failClick) throw new Error("Blocked");
        downloads.push({ href: this.href, filename: this.download });
      } }),
    },
    URL: class extends URL {
      static createObjectURL(blob) { assert.ok(blob instanceof Blob); return "blob:kit"; }
      static revokeObjectURL(url) { released.push(url); }
    },
    fetch: async (url, init) => {
      requests.push({ url, init });
      const headers = { "Content-Type": contentType };
      if (header !== null) headers["X-Toposync-Kit-Id"] = header;
      const payload = init.method === "POST" ? attachment
        : init.method === "DELETE" ? { ok: true } : { agents: [] };
      const response = new Response(body ?? JSON.stringify(payload), { status, headers });
      if (init.method === "POST" && response.ok) {
        const blob = response.blob.bind(response);
        response.blob = async () => {
          const result = await blob();
          afterBlob?.();
          return result;
        };
      }
      return response;
    },
  };
  vm.createContext(context);
  vm.runInContext(read("packages/plugin-api/basePath.js"), context);
  context.require = () => context.module.exports;
  vm.runInContext(code, context);
  return { api: context.exports, requests, downloads, released, window: context.window };
}

test("only owners get the agent panel, with two optional permissions initially off", () => {
  const { api, window } = harness();
  const modules = {
    "../../util/i18n": { i18n: { useI18n: () => ({ t: key => key, locale: "en" }) } },
    "../../util/agentAccess": api,
    "../Modal": { Modal: () => null },
  };
  function load(name, extension = "tsx") {
    const context = {
      exports: {}, window, URL,
      require: key => modules[key] ?? require(key),
    };
    const source = ts.transpileModule(read(`src/ui/screens/${name}.${extension}`), {
      compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
    }).outputText;
    vm.runInNewContext(source, context);
    return context.exports;
  }
  modules["./agentRecovery"] = load("agentRecovery", "ts");
  modules["./AgentAccessPanel"] = load("AgentAccessPanel");
  const { AccessScreen } = load("AccessScreen");
  const screen = (role, id = role) => renderToStaticMarkup(React.createElement(AccessScreen, {
    authMode: "enforced", authUser: { role, id },
  }));
  assert.doesNotMatch(screen("admin"), /agents\.title/);
  assert.match(screen("owner"), /agents\.title/);
  const panel = authMode => renderToStaticMarkup(React.createElement(modules["./AgentAccessPanel"].AgentAccessPanel, {
    authMode, ownerId: "owner", active: true,
  }));
  const direct = panel("enforced");
  assert.match(direct, /value="30"/);
  assert.match(direct, /value="https:\/\/home.test\/toposync"/);
  assert.match(direct, /agents\.operate_hint/);
  assert.match(direct, /value="operate" selected/);
  assert.equal(direct.match(/type="checkbox"/g).length, 2);
  assert.doesNotMatch(direct, /checked=/);
  for (const mode of ["bypass", "ingress"]) {
    assert.match(panel(mode), /agents\.unavailable/);
    assert.doesNotMatch(panel(mode), /<form/);
  }
  const recovery = modules["./agentRecovery"];
  const scope = recovery.agentSession("enforced", "owner");
  const stored = new Map([[`toposync.agent.issue:${scope}`, kitId]]);
  window.sessionStorage = { getItem: key => stored.get(key), removeItem: key => stored.delete(key) };
  assert.match(screen("owner"), /id="agent-label"/);
  assert.doesNotMatch(screen("owner", "another"), /id="agent-label"/);
  assert.doesNotMatch(screen("admin", "owner"), /id="agent-label"/);
  recovery.clearAgentSession(scope);
  assert.doesNotMatch(screen("owner"), /id="agent-label"/);
});

test("agent addresses preserve direct reverse proxies and exclude Home Assistant sessions", () => {
  const { api } = harness();
  assert.equal(api.agentBaseUrl("enforced"), settings.base_url);
  assert.equal(api.agentBaseUrl("hybrid"), settings.base_url);
  assert.equal(api.agentBaseUrl("bypass"), null);
  assert.equal(api.agentBaseUrl("ingress"), null);
  assert.equal(harness({ base: "/api/hassio_ingress/session/" }).api.agentBaseUrl("hybrid"), null);
  assert.equal(harness({ base: "/", pathname: "/api/hassio_ingress/session/settings" }).api.agentBaseUrl("hybrid"), null);
  for (const address of ["http://192.168.1.2:8000", "https://home.test/toposync/", "http://localhost:8000",
    "http://127.0.0.2", "http://10.0.0.1", "http://172.16.0.1", "http://172.31.255.255",
    "http://[::1]", "http://[fc00::1]", "http://[fdff::1]", "https://example.org/site-1/toposync"]) {
    assert.equal(api.validAgentAddress(address), true, address);
  }
  for (const address of ["file:///tmp", "https://a:b@host", "https://host?key=x", "https://host#test",
    "http://example.org", "http://172.15.0.1", "http://172.32.0.1", "http://192.169.0.1", "http://[fe80::1]",
    "http://[2001:db8::1]", "http://127.1", "https://example.org/../test", "https://example.org/path/./test",
    "https://example.org/%20", "https://example.org:0", "https://example.org/x y", "http://127.0.0.1.evil",
    "https://host/api/hassio_ingress/session", "https://host/ingress/session", "https://host/api/%68assio_ingress/session"]) {
    assert.equal(api.validAgentAddress(address), false, address);
  }
});

test("management honors base paths, requests one download and releases the temporary URL", async () => {
  const { api, requests, downloads, released } = harness();
  assert.equal((await api.listAgents()).length, 0);
  assert.equal(await api.downloadAgentKit(settings), undefined);
  await api.revokeAgent("id/42");
  assert.deepEqual(requests.map(({ url }) => url), ["/toposync/api/access/agents",
    "/toposync/api/access/agents", "/toposync/api/access/agents/id%2F42"]);
  assert.equal(requests[1].init.method, "POST");
  assert.equal(requests[1].init.cache, "no-store");
  assert.equal(requests[1].init.redirect, "error");
  assert.deepEqual(JSON.parse(requests[1].init.body), settings);
  assert.equal(requests[2].init.method, "DELETE");
  assert.deepEqual(downloads, [{ href: "blob:kit", filename: `toposync-agent-${kitId}.json` }]);
  assert.deepEqual(released, ["blob:kit"]);
});

test("failed requests never trigger downloads and blocked clicks still release the URL", async () => {
  const failed = harness({ status: 403 });
  await assert.rejects(failed.api.downloadAgentKit(settings), { status: 403 });
  assert.equal(failed.downloads.length, 0);
  const blocked = harness({ failClick: true });
  await assert.rejects(blocked.api.downloadAgentKit(settings), /Blocked/);
  assert.deepEqual(blocked.released, ["blob:kit"]);
});

test("request identifiers use secure UUID v4, including private HTTP and no insecure fallback", () => {
  const { api } = harness({ crypto: { randomUUID: () => requestId } });
  assert.equal(api.createAgentRequestId(), requestId);
  assert.equal(api.agentKitId(requestId), kitId);
  assert.equal(api.agentKitFilename(kitId), `toposync-agent-${kitId}.json`);
  for (const [value, expected] of [
    [0, "00000000-0000-4000-8000-000000000000"], [255, "ffffffff-ffff-4fff-bfff-ffffffffffff"],
  ]) {
    const fallback = harness({ crypto: { getRandomValues: bytes => bytes.fill(value) } }).api;
    assert.equal(fallback.createAgentRequestId(), expected);
    assert.equal(fallback.agentKitId(expected), expected.replaceAll("-", ""));
  }
  assert.throws(() => harness().api.createAgentRequestId(), /Secure randomness/);
  assert.throws(() => api.agentKitFilename("../file"), /Invalid agent/);
});

test("public references expand only the prefixes in conflict, even for identical labels", () => {
  const { api } = harness();
  const second = kitId.slice(0, -1) + "8";
  const third = "012345679" + kitId.slice(9);
  const other = "e" + kitId.slice(1);
  const ids = [second, other, third, kitId, kitId];
  const references = api.agentReferences(ids.map(id => ({ ...agent, id })));
  assert.deepEqual(Object.fromEntries(references), {
    [kitId]: kitId, [second]: second, [third]: "012345679", [other]: "e1234567",
  });
  assert.equal(api.agentReferences([agent]).get(kitId), "01234567");
});

test("an invalid or missing request reference cannot create a token", async () => {
  const { api, requests } = harness();
  for (const request_id of [undefined, kitId, requestId.toUpperCase(), requestId.replace("-4", "-7"),
    requestId.replace("-8fab", "-cfab"), requestId + "x"]) {
    await assert.rejects(api.downloadAgentKit({ ...settings, request_id }), /Invalid agent request/);
  }
  await assert.rejects(api.downloadAgentKit({ ...settings, base_url: "https://user@host" }), /Invalid agent address/);
  assert.equal(requests.length, 0);
});

test("a download requires the matching server reference and a nonempty JSON blob", async () => {
  for (const options of [
    { header: null }, { header: "wrong" }, { header: "f".repeat(32) }, { header: kitId.toUpperCase() },
    { contentType: "application/jsonp" }, { contentType: "text/html" }, { body: "" },
  ]) {
    const { api, downloads, released } = harness(options);
    await assert.rejects(api.downloadAgentKit(settings));
    assert.deepEqual(downloads, []);
    assert.deepEqual(released, []);
  }
});

test("a valid header cannot vouch for a truncated or mismatched attachment", async () => {
  for (const body of [
    '{"token":"private-value', JSON.stringify({ ...attachment, id: "a".repeat(32) }),
    JSON.stringify({ ...attachment, token: "" }), JSON.stringify({ ...attachment, scopes: ["read", "images"] }),
    JSON.stringify({ ...attachment, catalog_url: "https://another.test/api/catalog" }),
  ]) {
    const { api, downloads } = harness({ body });
    await assert.rejects(api.downloadAgentKit(settings), { message: "Invalid agent kit attachment" });
    assert.deepEqual(downloads, []);
  }
  const { api } = harness();
  await api.downloadAgentKit({ ...settings, base_url: settings.base_url + "/" });
});

test("canceling between the body and click prevents a download after the owner changes", async () => {
  const controller = new AbortController();
  const { api, downloads, requests, released } = harness({ afterBlob: () => controller.abort() });
  await assert.rejects(api.downloadAgentKit(settings, controller.signal), { name: "AbortError" });
  assert.equal(requests[0].init.signal, controller.signal);
  assert.deepEqual(downloads, []);
  assert.deepEqual(released, []);
});

test("management reports HTTP status without forwarding server details, and identifies invalid fields", async () => {
  for (const status of [400, 401, 403, 404, 409, 422, 500]) {
    const { api, downloads } = harness({ status, body: JSON.stringify({ detail: "private" }) });
    for (const call of [() => api.listAgents(), () => api.revokeAgent(kitId), () => api.downloadAgentKit(settings)]) {
      await assert.rejects(call(), error => error.status === status && !error.message.includes("private"));
    }
    assert.deepEqual(downloads, []);
  }
  for (const field of ["label", "ttl_days", "base_url", "unexpected"]) {
    const body = JSON.stringify({ detail: [{ loc: ["body", field], input: "private" }] });
    const { api } = harness({ status: 422, body });
    await assert.rejects(api.downloadAgentKit(settings), error => {
      assert.equal(error.status, 422);
      assert.equal(error.field, field === "unexpected" ? undefined : field);
      assert.doesNotMatch(JSON.stringify(error), /private/);
      return true;
    });
  }
});

test("reconciliation rejects malformed lists and ambiguous revocations", async () => {
  for (const data of [null, {}, { agents: 0 }, { agents: [null] }, { agents: [{ id: kitId }] },
    { agents: [agent, agent] }, { agents: [{ ...agent, id: "invalid" }] }, { agents: [{ ...agent, images: 0 }] }]) {
    const { api } = harness({ body: JSON.stringify(data) });
    await assert.rejects(api.listAgents(), /Invalid agent list/);
  }
  const { api, requests } = harness({ body: JSON.stringify({ agents: [{ ...agent, token: "dummy" }] }) });
  const { signal } = new AbortController();
  assert.deepEqual(JSON.parse(JSON.stringify(await api.listAgents(signal))), [agent]);
  await assert.rejects(api.revokeAgent(kitId, signal), /unconfirmed/);
  for (const { init } of requests) {
    assert.equal(init.signal, signal);
    assert.equal(init.cache, "no-store");
    assert.equal(init.redirect, "error");
  }
});
