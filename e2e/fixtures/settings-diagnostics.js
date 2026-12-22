const { expect } = require("@playwright/test");

const blocked = {
  status: 503,
  headers: { "X-Toposync-Configuration": "degraded" },
  json: { detail: { error: "config_unavailable" } },
};
const lastConfirmed = "2026-12-05T19:42:33Z";

async function openSettings(page, { locale, prefix = "", manage, initial = "degraded" }) {
  const fixture = { checks: 0, writes: [], response: { json: {
    state: initial, can_manage: manage, last_confirmed_at: manage ? lastConfirmed : null,
  } } };
  const composition = { id: "fixture", name: "Fixture", elements: [] };
  const reads = {
    "/api/auth/status": { mode: "enforced", authenticated: true, user: {
      id: "user", username: "fixture", display_name: "Fixture", role: manage ? "owner" : "member", grants: [],
    } },
    "/api/extensions": [],
    "/api/composition": composition,
    "/api/compositions": { active_composition_id: composition.id, compositions: [composition] },
    "/api/settings": { core: {}, extensions: {} },
    "/api/notifications/count": { total: 0, by_priority: {}, unread_total: 0, unread_by_priority: {} },
  };
  await page.addInitScript(({ locale, prefix }) => {
    localStorage.setItem("toposync.locale", locale);
    localStorage.setItem("toposync.render_mode.v1", "2d");
    window.__TOPOSYNC_PUBLIC_BASE_PATH__ = prefix;
  }, { locale, prefix });
  await page.route("**/api/**", async route => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (!pathname.startsWith(prefix + "/api/")) return route.fulfill({ status: 404 });
    const path = pathname.slice(prefix.length);
    if (request.method() !== "GET") {
      fixture.writes.push(path);
      if (path === "/api/conflict") return route.fulfill({ status: 409, json: { detail: { error: "config_revision_conflict" } } });
      return route.fulfill(blocked);
    }
    if (path === "/api/settings/diagnostics") {
      fixture.checks++;
      return route.fulfill(await fixture.response);
    }
    if (path === "/api/settings" && !manage) return route.fulfill({ status: 403, json: { detail: "Denied" } });
    if (path === "/api/notifications/stream") return route.fulfill({ status: 204 });
    return route.fulfill({ json: reads[path] ?? {} });
  });
  await page.goto(prefix + "/settings");
  await expect(page.locator(".settingsRoot")).toBeVisible();
  await expect.poll(() => fixture.checks).toBe(1);
  return fixture;
}

module.exports = { blocked, lastConfirmed, openSettings };
