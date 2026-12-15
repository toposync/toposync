const { test, expect } = require("@playwright/test");
const { deferred } = require("./fixtures/composition");

const preview = {
  composition_id: "studio", composition_action: "create",
  package_sha256: "a".repeat(64), destination_revision: "b".repeat(64),
  create_files: ["files/chair.glb"], reuse_files: [], conflicts: [], pending: [],
  restart_required: false, sources: [], pipeline_names: [],
};
const packageFile = { name: "studio.zip", mimeType: "application/zip", buffer: Buffer.from("archive") };

async function openPackage(page, { prefix = "", locale = "en" } = {}) {
  const composition = { id: "current", name: "Current space", elements: [] };
  const state = {
    responses: {
      preview: { json: preview }, sources: { json: [] },
      import: { json: { ...preview, applied: true } },
    },
    calls: { preview: [], sources: [], import: [], export: [] },
    index: { json: { active_composition_id: composition.id, compositions: [composition] } },
    diagnostics: { state: "ok", can_manage: true },
  };
  await page.addInitScript(({ prefix, locale }) => {
    window.__TOPOSYNC_PUBLIC_BASE_PATH__ = prefix;
    localStorage.setItem("toposync.locale", locale);
    localStorage.setItem("toposync.render_mode.v1", "2d");
  }, { prefix, locale });
  await page.route("**/api/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (!path.startsWith(prefix + "/api/")) return route.fulfill({ status: 404 });
    const endpoint = path.slice(prefix.length);
    const operation = endpoint === "/api/compositions/current/package" ? "export"
      : endpoint.match(/^\/api\/compositions\/package\/(preview|sources|import)$/)?.[1];
    if (operation) {
      state.calls[operation].push(request);
      return route.fulfill(await state.responses[operation]);
    }
    if (endpoint === "/api/compositions") return route.fulfill(state.index);
    if (endpoint === "/api/notifications/stream") return route.fulfill({ status: 204 });
    return route.fulfill({ json: ({
      "/api/auth/status": { mode: "bypass", authenticated: true },
      "/api/extensions": [],
      "/api/maps/compositions": [],
      "/api/composition": composition,
      "/api/settings": { core: {}, extensions: {} },
      "/api/settings/diagnostics": state.diagnostics,
      "/api/notifications/count": { total: 0, by_priority: {}, unread_total: 0, unread_by_priority: {} },
    })[endpoint] ?? {} });
  });
  await page.goto(prefix + "/");
  await page.getByRole("button", { name: /Current space/ }).first().click();
  const panel = page.locator("details").filter({ has: page.locator("input[type=file]") });
  await panel.locator("summary").click();
  const file = panel.locator("input[type=file]");
  await file.setInputFiles(packageFile);
  return {
    state, panel, file,
    review: panel.getByRole("button", { name: /Preview import|Visualizar importação/ }),
    apply: panel.getByRole("button", { name: /Apply reviewed import|Aplicar importação revisada/ }),
    download: panel.getByRole("button", { name: /Download selected composition|Baixar composição selecionada/ }),
    error: panel.getByRole("alert"),
  };
}

test("an incomplete package identifies the element and explains recovery in Portuguese under ingress", async ({ page }) => {
  const { state, panel, download, error, review, apply } = await openPackage(page, { locale: "pt-BR", prefix: "/ingress/token" });
  state.responses.export = { status: 400, json: { detail: "invalid_element_resources:chair" } };
  await download.click();
  await expect(error).toContainText(/chair.*importe.*origem/i);
  state.responses.export = { status: 503, json: { detail: "package_storage_unavailable" } };
  await download.click();
  await expect(error).toContainText(/espaço livre.*prévia/i);
  state.responses.preview = { json: { ...preview, conflicts: [
    "required_file_missing:chair", "extension_required:com.toposync.models",
    "element_provider_required:table", "undeclared_package_file", "other:private-marker",
  ] } };
  await review.click();
  await expect(panel).toContainText(/chair.*exporte/i);
  await expect(panel).toContainText("com.toposync.models");
  await expect(panel).toContainText("table");
  await expect(panel).not.toContainText(/private-marker|required_file_missing|undeclared_package_file/);
  await expect(apply).toBeDisabled();
  expect(state.calls.sources).toHaveLength(0);
});

test("optional files allow a single import and a failed refresh only retries the list", async ({ page }) => {
  const { state, panel, review, apply, error } = await openPackage(page);
  const report = { ...preview, pending: ["optional_file_missing:chair", "missing_source_file:files/private-marker.png"] };
  state.responses.preview = { json: report };
  await review.click();
  await expect(apply).toBeEnabled();
  await expect(panel).toContainText(/preview image/i);
  await expect(panel).not.toContainText(/optional_file_missing|missing_source_file|private-marker/);
  expect(state.calls.sources).toHaveLength(0);

  const held = deferred();
  state.responses.import = held.promise;
  state.index = { status: 500, json: { detail: "private-marker" } };
  await apply.evaluate(button => { button.click(); button.click(); });
  await expect.poll(() => state.calls.import.length).toBe(1);
  await expect(apply).toBeDisabled();
  const request = state.calls.import[0];
  expect(request.headers()["x-destination-revision"]).toBe(report.destination_revision);
  expect(request.headers()["x-package-sha256"]).toBe(report.package_sha256);
  expect(request.postDataBuffer()).toEqual(packageFile.buffer);
  held.resolve({ json: { ...report, applied: true } });
  await expect(panel.getByRole("status")).toContainText(/imported.*list/i);
  await expect(error).toHaveCount(0);
  await expect(apply).toBeDisabled();
  state.index = { json: { active_composition_id: "current", compositions: [{ id: "studio", name: "New studio" }] } };
  await panel.getByRole("button", { name: "Refresh composition list" }).click();
  await expect(page.locator(".compositionSelectButton").filter({ hasText: "New studio" })).toBeVisible();
  expect(state.calls.import).toHaveLength(1);
});

test("a failed review invalidates approval without losing the file or camera mapping", async ({ page }) => {
  const { state, panel, file, review, apply, error } = await openPackage(page);
  const report = { ...preview, sources: [{ camera_id: "door", source_id: "main" }] };
  state.responses.preview = { json: { ...report, conflicts: ["explicit_source_mapping_required:door/main"] } };
  state.responses.sources = { json: [{ id: "front/stream", name: "Front" }] };
  await review.click();
  const choice = panel.getByRole("combobox");
  await choice.selectOption("front/stream");
  await expect(apply).toBeDisabled();
  state.responses.preview = { json: report };
  await review.click();
  await expect(apply).toBeEnabled();
  expect(JSON.parse(state.calls.preview[1].headers()["x-composition-mapping"])).toEqual({ "door/main": "front/stream" });
  state.responses.sources = { json: { unexpected: "private-marker" } };
  await review.click();
  await expect(error).toContainText(/sources/i);
  await expect(apply).toBeDisabled();
  await expect(choice).toHaveValue("front/stream");
  state.responses.sources = { json: [{ id: "front/stream", name: "Front" }] };
  state.responses.preview = { json: { ...report, package_sha256: "private-marker" } };
  await review.click();
  await expect(error).toContainText(/preview/i);
  await expect(apply).toBeDisabled();
  await expect(choice).toHaveValue("front/stream");
  await expect(file).toHaveValue(/studio.zip$/);
  await expect(panel).not.toContainText("private-marker");
  expect(state.calls.import).toHaveLength(0);
});

test("revision and configuration failures require fresh review and never reveal server details", async ({ page }) => {
  const { state, panel, review, apply, error, file } = await openPackage(page);
  for (const [status, detail, expected] of [
    [409, "package_preview_changed", /changed.*preview/i],
    [409, { conflicts: ["required_file_missing:chair"] }, /chair.*required file/i],
    [409, { error: "config_revision_conflict" }, /changed.*preview/i],
    [503, "package_storage_unavailable", /free space.*preview/i],
    [503, { error: "config_write_failed" }, /save/i],
    [503, { error: "config_unavailable" }, /configuration/i],
  ]) {
    await review.click();
    await expect(apply).toBeEnabled();
    const blocked = detail.error === "config_unavailable";
    if (blocked) state.diagnostics = { state: "degraded", can_manage: true };
    state.responses.import = {
      status,
      json: { detail, cause: "private-marker" },
      headers: blocked ? { "X-Toposync-Configuration": "degraded" } : {},
    };
    await apply.click();
    await expect(error).toContainText(expected);
    await expect(panel).not.toContainText(/config_|private-marker|package_preview_changed/);
    await expect(apply).toBeDisabled();
    await expect(file).toHaveValue(/studio.zip$/);
  }
  await expect(page.locator(".configurationNotice")).toContainText("last valid version");
});

test("an unconfirmed response never reports success or permits a blind retry", async ({ page }) => {
  const { state, panel, review, apply, error, download } = await openPackage(page);
  state.responses.export = { status: 400, json: { detail: "private-marker" } };
  await download.click();
  await expect(error).toBeVisible();
  await expect(error).not.toContainText("private-marker");
  for (const result of [preview, { ...preview, applied: true, composition_id: "different" }]) {
    await review.click();
    await expect(apply).toBeEnabled();
    state.responses.import = { json: result };
    await apply.click();
    await expect(error).toContainText(/confirm.*composition list/i);
    await expect(panel).not.toContainText("Imported.");
    await expect(apply).toBeDisabled();
  }
});

test("changing the destination requires a new review with the same file", async ({ page }) => {
  const { state, panel, review, apply, file } = await openPackage(page);
  const report = { ...preview, sources: [{ camera_id: "pátio", source_id: "main" }] };
  state.responses.preview = { json: report };
  state.responses.sources = { json: [
    { id: "front/main", name: "Front" }, { id: "園/main", name: "Garden" },
  ] };
  await review.click();
  const choice = panel.getByRole("combobox");
  await choice.selectOption("front/main");
  await review.click();
  await expect(apply).toBeEnabled();
  await choice.selectOption("園/main");
  await expect(apply).toBeDisabled();
  await review.click();
  await expect(apply).toBeEnabled();
  state.responses.import = { status: 503, json: { detail: "package_storage_unavailable" } };
  await apply.click();
  await expect(panel.getByRole("alert")).toContainText(/free space.*preview/i);
  expect(JSON.parse(state.calls.import[0].headers()["x-composition-mapping"])).toEqual({ "pátio/main": "園/main" });
  await expect(choice).toHaveValue("園/main");
  await expect(file).toHaveValue(/studio.zip$/);
  await expect(apply).toBeDisabled();
});
