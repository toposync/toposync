const { test, expect } = require("@playwright/test");
const { openSettings } = require("./fixtures/settings-diagnostics");
const { installNetworkClient } = require("./fixtures/network-client");

for (const prefix of ["", "/ingress/isolated"]) {
  test('direct settings route, file and event recovery at ' + (prefix || "/"), async ({ page }) => {
    await page.addInitScript(() => {
      window.initialNetwork = { fetch, EventSource };
    });
    await openSettings(page, { prefix, locale: "en", manage: true, initial: "ok" });
    expect(await page.evaluate(() =>
      window.initialNetwork.fetch === fetch && window.initialNetwork.EventSource === EventSource
    )).toBe(true);
    await installNetworkClient(page);
    const requests = [];
    const lastIds = [];
    await page.route("**/fixture-network/**", async route => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      requests.push([request.method(), path]);
      if (path.endsWith("/events")) {
        lastIds.push(request.headers()["last-event-id"]);
        const id = lastIds.length;
        return route.fulfill({
          contentType: "text/event-stream",
          body: "retry: 50\nid: " + id + "\ndata: " + id + "\n\n",
        });
      }
      if (path.endsWith("/upload")) {
        expect(request.postDataBuffer().toString()).toContain('filename="probe.txt"');
        return route.fulfill({ json: { saved: true } });
      }
      if (path.endsWith("/error")) return route.fulfill({ status: 502, body: "Gateway busy" });
      return route.fulfill({ contentType: "application/octet-stream", body: Buffer.from([0, 255]) });
    });

    const result = await page.evaluate(async () => {
      const client = window.fixtureClient;
      const path = client.resolveToposyncUrl("/extensions/fixture-network/asset");
      const asset = await client.fetchToposync(path);
      const form = new FormData();
      form.append("file", new Blob(["sample"]), "probe.txt");
      const upload = await client.requestForm("/api/fixture-network/upload", form);
      const error = await client.requestJson("/api/fixture-network/error").catch(e => [e.status, e.message]);
      const controller = new AbortController();
      controller.abort();
      const aborted = await client.fetchToposync("/api/fixture-network/cancel", {
        signal: controller.signal,
      }).catch(e => e.name);
      const events = await new Promise(resolve => {
        const values = [];
        const stream = new EventSource(client.resolveToposyncUrl("/api/fixture-network/events"));
        stream.onmessage = event => {
          values.push(event.data);
          if (values.length === 2) {
            stream.close();
            resolve(values);
          }
        };
      });
      return {
        bytes: [...new Uint8Array(await asset.arrayBuffer())], upload, error, aborted, events,
        remote: client.resolveToposyncUrl("https://external.invalid/asset"),
      };
    });
    expect(result).toEqual({
      bytes: [0, 255], upload: { saved: true }, error: [502, "Gateway busy"],
      aborted: "AbortError", events: ["1", "2"], remote: "https://external.invalid/asset",
    });
    expect(requests).toEqual([
      ["GET", prefix + "/extensions/fixture-network/asset"],
      ["POST", prefix + "/api/fixture-network/upload"],
      ["GET", prefix + "/api/fixture-network/error"],
      ["GET", prefix + "/api/fixture-network/events"],
      ["GET", prefix + "/api/fixture-network/events"],
    ]);
    expect(lastIds).toEqual([undefined, "1"]);
  });
}
