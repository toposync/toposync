const { test, expect } = require("@playwright/test");

const { installNetworkClient } = require("./fixtures/network-client");

const { blocked, lastConfirmed, openSettings } = require("./fixtures/settings-diagnostics");

test("a manager can verify recovery by keyboard without losing the warning after a failed check", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 840 });
  const fixture = await openSettings(page, { locale: "pt-BR", manage: true });
  const notice = page.locator(".configurationNotice");
  const message = "Configuração não carregada. A última versão válida continua em uso. Corrija o arquivo e tente novamente.";
  await expect(notice.getByRole("alert")).toHaveText(message);
  await expect(notice).toContainText("Última confirmação em");
  expect(await notice.evaluate(node => node.getBoundingClientRect().bottom <=
    document.querySelector(".settingsRoot").getBoundingClientRect().top)).toBeTruthy();
  const button = notice.getByRole("button", { name: "Verificar novamente" });
  let release;
  fixture.response = new Promise(resolve => { release = resolve; });
  await button.focus();
  await page.keyboard.press("Enter");
  await expect(button).toBeDisabled();
  await expect(page.getByText("Verificando a configuração…")).toBeVisible();
  await page.keyboard.press("Enter");
  release({ ...blocked, json: { detail: { error: "config_unavailable", cause: "private-file-marker" } } });
  await expect(page.getByText("Não foi possível verificar a configuração. Tente novamente.")).toBeVisible();
  await expect(notice.getByRole("alert")).toHaveText(message);
  await expect(page.locator("body")).not.toContainText("private-file-marker");
  await expect(button).toBeFocused();
  expect(fixture.checks).toBe(2);
  fixture.response = { json: { state: "ok", can_manage: true, last_confirmed_at: lastConfirmed } };
  await page.keyboard.press("Enter");
  await expect(notice).toHaveCount(0);
  await expect(page.locator(".appShell")).toBeFocused();
  expect(fixture.checks).toBe(3);
  expect(fixture.writes).toEqual([]);
});

test("an ingress user with no settings access sees only an availability warning and can recover", async ({ page }) => {
  const fixture = await openSettings(page, { locale: "en", manage: false, prefix: "/ingress/isolated", initial: "ok" });
  const notice = page.locator(".configurationNotice");
  await installNetworkClient(page);
  const send = path => page.evaluate(async path => (await window.fixtureClient.fetchToposync(path, { method: "POST" })).json(), path);
  expect(await send("/api/conflict")).toEqual({ detail: { error: "config_revision_conflict" } });
  await expect(notice).toHaveCount(0);
  fixture.response = { json: { state: "degraded", can_manage: false, last_confirmed_at: lastConfirmed } };
  expect(await send("/api/compositions")).toEqual(blocked.json);
  await expect(notice.getByRole("alert")).toHaveText("Changes cannot be saved right now. Try again later.");
  await expect(notice).not.toContainText("Last confirmed");
  await expect(notice).not.toContainText("file");
  await expect(notice.getByRole("button", { name: "Check again" })).toBeEnabled();
  expect(fixture.checks).toBe(2);
  fixture.response = { json: { state: "ok", can_manage: false, last_confirmed_at: null } };
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(notice).toHaveCount(0);
  expect(fixture.checks).toBe(3);
  expect(fixture.writes).toEqual(["/api/conflict", "/api/compositions"]);
});

test("a blocked write supersedes a stale successful check and an expired session clears the notice", async ({ page }) => {
  const fixture = await openSettings(page, { locale: "en", manage: true });
  const notice = page.locator(".configurationNotice");
  const verify = notice.getByRole("button", { name: "Check again" });
  await page.getByRole("button", { name: /^Spaces\b/ }).click();
  const name = page.locator(".compositionsSettingsCreate input");
  await name.fill("New space");
  let completeStaleCheck;
  fixture.response = new Promise(resolve => { completeStaleCheck = resolve; });
  await verify.click();
  await expect.poll(() => fixture.checks).toBe(2);
  fixture.response = { json: { state: "degraded", can_manage: true, last_confirmed_at: lastConfirmed } };
  await page.locator(".compositionsSettingsCreate button").click();
  await expect(page.locator(".settingsFooterStatus")).toHaveText("Unsaved changes");
  await expect(name).toHaveValue("New space");
  await expect.poll(() => fixture.checks).toBe(3);
  completeStaleCheck({ json: { state: "ok", can_manage: true, last_confirmed_at: lastConfirmed } });
  await expect(verify).toBeEnabled();
  await expect(notice.getByRole("alert")).toContainText("The last valid version is still in use");
  fixture.response = { status: 401, json: { detail: "Authentication required" } };
  await verify.click();
  await expect(notice).toHaveCount(0);
});
