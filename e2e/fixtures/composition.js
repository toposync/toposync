const { expect } = require("@playwright/test");

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

async function compositionFixture(page, { locale = "en", renderMode = "2d" } = {}) {
  const composition = { id: "persistence-fixture", name: "Persistence fixture", elements: [] };
  const other = { id: "other", name: "Other space", elements: [] };
  const records = new Map([composition, other].map(value => [value.id, value]));
  let current = composition;
  const writes = [];
  const unexpectedWrites = [];
  const actions = [];
  const fixture = { composition, other, writes, unexpectedWrites, actions, put: null, afterOperation: null, read: null };
  const index = () => ({
    active_composition_id: current.id,
    compositions: [...records.values()].map(({ id, name }) => ({ id, name })),
  });
  await page.addInitScript(({ locale, renderMode }) => {
    localStorage.setItem("toposync.locale", locale);
    localStorage.setItem("toposync.render_mode.v1", renderMode);
  }, { locale, renderMode });
  await page.route("**/api/**", async route => {
    const request = route.request();
    const method = request.method();
    const path = new URL(request.url()).pathname;
    const respond = json => route.fulfill({ json });
    if (method === "GET") {
      if (path === "/api/auth/status") return respond({ mode: "bypass", authenticated: true });
      if (path === "/api/extensions" || path === "/api/maps/compositions") return respond([]);
      if (path === "/api/settings/diagnostics") return respond({ state: "ok", can_manage: true });
      if (path === "/api/settings") return respond({ core: {}, extensions: {} });
      if (path === "/api/compositions") return respond(index());
      if (path === "/api/composition") {
        if (fixture.read) return fixture.read(route, current);
        return respond(current);
      }
      if (path === "/api/notifications/stream") return route.fulfill({ status: 204 });
      if (path === "/api/notifications/count") return respond({ total: 0, unread_total: 0, by_priority: {}, unread_by_priority: {} });
      return respond({});
    }
    if (path === "/api/composition" && method === "PUT") {
      const updated = request.postDataJSON();
      writes.push(updated);
      if (fixture.put && await fixture.put(route, updated)) return;
      records.set(updated.id, updated);
      current = updated;
      return respond(updated);
    }
    const match = /^\/api\/compositions(?:\/([^/]+)(\/activate)?)?$/.exec(path);
    if (match) {
      const [, id, activate] = match;
      actions.push(method + " " + path);
      let response;
      if (method === "POST" && activate) {
        current = records.get(id);
        response = current;
      } else if (method === "POST" && !id) {
        const body = request.postDataJSON();
        current = { id: body.id ?? "new-space", name: body.name, elements: [] };
        records.set(current.id, current);
        response = current;
      } else if (method === "PATCH" && id) {
        response = { ...records.get(id), name: request.postDataJSON().name };
        records.set(id, response);
        if (id === current.id) current = response;
      } else if (method === "DELETE" && id) {
        records.delete(id);
        if (id === current.id) current = records.values().next().value;
        response = { ...index(), active_composition: current };
      }
      if (response) {
        if (fixture.afterOperation) return fixture.afterOperation(route, response);
        return respond(response);
      }
    }
    unexpectedWrites.push(method + " " + path);
    return route.abort();
  });
  return fixture;
}

const selector = page => page.getByRole("button", { name: "Space: Persistence fixture", exact: true });
const otherSpace = page => page.locator(".compositionSelectButton").filter({ hasText: "Other space" });

async function editAndDraw(page, name = "Persistence fixture") {
  await page.goto("/");
  await expect(page.getByRole("button", { name: "Space: " + name, exact: true })).toBeVisible();
  await page.locator('button[aria-label="Edit"]').click();
  await page.getByRole("button", { name: "Measure", exact: true }).click();
  const canvas = page.locator("canvas.viewportCanvas");
  const box = await canvas.boundingBox();
  expect(box).not.toBeNull();
  await page.mouse.move(box.x + box.width * 0.6, box.y + box.height * 0.5);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width * 0.8, box.y + box.height * 0.65, { steps: 5 });
  await page.mouse.up();
  await expect(canvas).toBeFocused();
  return canvas;
}

module.exports = { editAndDraw, compositionFixture, deferred, selector, otherSpace };
