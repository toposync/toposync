const { test, expect } = require("@playwright/test");
const { openComponent } = require("./fixtures/openComponent");
const { deferred } = require("./fixtures/composition");

for (const dimension of ["2", "3"]) {
  test("spatial " + dimension + "D releases old sources and ignores a late pose", async ({ page }) => {
    const errors = [], unexpected = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.addInitScript(value => localStorage.setItem("dimension", value), dimension);
    const variants = ["a", "b"].map(id => ({ id, camera_source_id: id, transmission_id: "video-" + id, role: id === "a" ? "sub" : "main" }));
    let single = false, pan = 0, block = false;
    const pending = deferred(), release = deferred();
    await page.route("**/api/**", async route => {
      const url = new URL(route.request().url()), path = url.pathname;
      const json = value => route.fulfill({ json: value });
      if (path === "/api/streams/live-views") return json([{ id: "live", camera_id: "cam", variants: single ? variants.slice(1) : variants }]);
      if (path === "/api/cameras/index") return json({ cameras: [{ id: "cam", control: { has_ptz: true } }] });
      const source = { camera_id: "cam", camera_source_id: url.searchParams.get("source_id") };
      if (path.endsWith("/ptz/presets")) return json({ ...source, presets: [] });
      if (path.endsWith("/ptz/status")) {
        if (block && url.searchParams.get("source_id") === "a") {
          pending.resolve();
          await release.promise;
          return json({ ...source, status: { pan: 0, tilt: 0 } });
        }
        return json({ ...source, status: { pan, tilt: 0, move_status: "moving" } });
      }
      if (path.endsWith("/playback")) {
        const variant = variants.find(item => item.id === url.searchParams.get("variant_id"));
        return json({ variant, live_view: { id: "live" }, camera_id: "cam", camera_source_id: variant.camera_source_id,
          transmission: { id: variant.transmission_id }, urls: { outputs: [{ protocol: "mse", output_id: "media", url: "/synthetic" }] } });
      }
      if (path.includes("/demand/")) return route.fulfill({ status: 204 });
      unexpected.push(path);
      return route.abort();
    });
    const trace = () => page.evaluate(() => window.events);
    await openComponent(page, "spatialSources");
    try {
      await expect.poll(async () => ({ events: await trace(), errors, unexpected })).toEqual({ events: ["start:a:a"], errors: [], unexpected: [] });
      pan = 0.5;
      await expect.poll(trace).toEqual(["start:a:a", "dispose:a:0", "start:b:b"]);
      block = true;
      await pending.promise;
      single = true;
      await page.evaluate(() => window.show("replacement"));
      await expect.poll(trace).toEqual(["start:a:a", "dispose:a:0", "start:b:b", "dispose:b:0", "start:b:b"]);
      release.resolve();
      await page.evaluate(() => window.show("replacement", false));
      await expect(page.getByText(/No active video source matches/)).toBeVisible();
      await expect.poll(trace).toEqual(["start:a:a", "dispose:a:0", "start:b:b", "dispose:b:0", "start:b:b", "dispose:b:0"]);
      expect(errors).toEqual([]);
      expect(unexpected).toEqual([]);
    } finally {
      release.resolve();
    }
  });
}
