const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { test } = require("node:test");

function client(prefix, responses = []) {
  const requests = [], events = [];
  const window = {
    __TOPOSYNC_PUBLIC_BASE_PATH__: prefix, location: new URL("https://home.test" + prefix + "/settings"),
    dispatchEvent: event => events.push(event.type),
  };
  const context = { window, URL, Event, module: {}, fetch: async (url, init) => {
    requests.push({ url, init });
    return responses.shift();
  } };
  vm.runInNewContext(fs.readFileSync(require.resolve("../packages/plugin-api/basePath"), "utf8"), context);
  return { api: context.module.exports, requests, events };
}

for (const prefix of ["", "/ingress/isolated"]) {
  test("local URLs resolve once and external resources are preserved under " + (prefix || "/"), () => {
    const { api } = client(prefix);
    for (const path of ["/api/settings", "/files/a%20b.png?q=1#x", "/extensions/demo/remoteEntry.js"]) {
      assert.equal(api.resolveToposyncUrl(path), prefix + path);
      assert.equal(api.resolveToposyncUrl(prefix + path), prefix + path);
      assert.equal(api.resolveToposyncUrl("https://home.test" + path), prefix + path);
    }
    for (const remote of ["https://media.test/a?q=1", "//cdn.test/x", "data:text/plain,ok", "blob:https://home.test/123"]) {
      assert.equal(api.resolveToposyncUrl(remote), remote);
    }
    for (const url of ["/stream?q=1", prefix + "/stream?q=1", "wss://home.test/stream?q=1", "https://home.test/stream?q=1"]) {
      assert.equal(api.resolveToposyncWebSocketUrl(url), "wss://home.test" + prefix + "/stream?q=1");
    }
    assert.equal(api.resolveToposyncWebSocketUrl("wss://remote.test/mse"), "wss://remote.test/mse");
  });

  test("one request per action with binary, form, cancellation and degraded feedback", async () => {
    const blocked = () => new Response("occupied", { status: 503, headers: { "X-Toposync-Configuration": "degraded" } });
    const { api, requests, events } = client(prefix, [
      new Response(new Uint8Array([65, 0, 255])), Response.json({ id: 42 }), new Response(null, {status: 204}),
      blocked(), blocked(), blocked(),
    ]);
    const signal = new AbortController().signal;
    const options = { method: "PUT", signal, headers: { "X-Test": "1" }, body: "payload" };
    const binary = await api.fetchToposync("/api/file", options);
    assert.deepEqual([...new Uint8Array(await binary.arrayBuffer())], [65, 0, 255]);
    assert.equal(requests[0].init, options);
    const form = new FormData();
    form.set("a", "b");
    assert.equal((await api.requestForm("/api/upload", form, { signal, method: "PATCH" })).id, 42);
    assert.equal(requests[1].init.body, form);
    assert.equal(requests[1].init.method, "PATCH");
    assert.equal(requests[1].init.signal, signal);
    await api.requestVoid("/api/item", { method: "DELETE" });
    await assert.rejects(api.requestJson("/api/compose"), { status: 503, message: "occupied" });
    assert.equal(await (await api.fetchToposync("/api/settings/diagnostics")).text(), "occupied");
    await api.fetchToposync("https://remote.test/api/test");
    assert.deepEqual(events, ["toposync:configuration-unavailable"]);
    assert.deepEqual(requests.map(item => item.url), [...["file", "upload", "item", "compose", "settings/diagnostics"]
      .map(path => prefix + "/api/" + path), "https://remote.test/api/test"]);
  });
}

test("JSON details and plain errors consume the body once and retain status", async () => {
  for (const [text, expected] of [['{"detail":{"error":"retry"}}', "retry"], ['{"detail":[{"msg":"missing"}]}', "missing"],
    ["  proxy unavailable ", "proxy unavailable"], ["", "fallback"], ["<html>gateway</html>", "fallback"]]) {
    const response = new Response(text, { status: 502 });
    const { api } = client("", [response]);
    await assert.rejects(api.requestVoid("/api/request", {}, "fallback"), { status: 502, message: expected });
    assert.ok(response.bodyUsed);
  }
});
