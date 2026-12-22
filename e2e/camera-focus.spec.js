const { test, expect } = require("@playwright/test");
const { openComponent } = require("./fixtures/openComponent");

for (const locale of ["pt-BR", "en"]) {
  test("PTZ focus follows source and server inventory, including at submission in " + locale, async ({ page }) => {
    await page.addInitScript(locale => localStorage.setItem("toposync.locale", locale), locale);
    const sent = [];
    await page.route("**/api/**", route => {
      const path = new URL(route.request().url()).pathname;
      if (path.endsWith("/presets")) {
        sent.push(route.request().postDataJSON());
        return route.fulfill({ json: { pipeline_name: "fixture" } });
      }
      const model = { model_id: "rfdetr_det_medium", display_name: "Detector", availability: "available", artifact_exists: true };
      return route.fulfill({ json: { ok: true, status: { vision: { task_catalogs: { detection: { items: [model] } } } } } });
    });
    await openComponent(page, "cameraFocus");
    await page.getByTestId("camera-recipe-people_individual").click();
    const focus = page.getByRole("checkbox", { name: /Focus PTZ|Direcionar o foco/ });
    await expect(focus).toHaveCount(0);
    await expect(page.getByText(/has no event|não fornece um evento/)).toBeVisible();
    await page.keyboard.press("Escape");
    await page.getByTestId("camera-recipe-presence_area").click();
    await focus.check();
    const submit = page.getByTestId("create-camera-flow");
    await expect(submit).toBeDisabled();
    const confirmation = page.getByRole("checkbox", { name: /I confirm|Confirmo/ });
    await confirmation.check();
    await expect(submit).toBeEnabled();
    const source = page.locator('select[id$="-source"]');
    await source.selectOption("fixed");
    await expect(focus).toHaveCount(0);
    await source.selectOption("main");
    await expect(focus).not.toBeChecked();
    await focus.check();
    await confirmation.check();
    await page.evaluate(() => window.catalog(["presence_area"], "read_failed"));
    await expect(focus).toHaveCount(0);
    await expect(page.getByText(/Refresh the flow list|Atualize a lista/)).toBeVisible();
    await page.evaluate(() => window.catalog([]));
    await expect(page.getByText(/PTZ Attention/)).toBeVisible();
    await page.evaluate(() => window.catalog(["presence_area"]));
    await expect(focus).not.toBeChecked();
    await focus.check();
    await confirmation.check();
    await page.evaluate(() => window.catalog(undefined));
    await expect(focus).toHaveCount(0);
    await submit.click();
    await expect.poll(() => sent.length).toBe(1);
    expect(sent[0]).toMatchObject({ enabled: false, enable_ptz_attention: false,
      ptz_attention_native_tracking_disabled_confirmed: false });
  });
}
