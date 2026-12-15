const { test, expect } = require("@playwright/test");
const { installPipelineEditorFixture, openPipelineEditor } = require("./fixtures/pipeline-editor");

let fixture;
test.beforeEach(async ({ page }) => {
  fixture = await installPipelineEditorFixture(page);
  await page.addInitScript(() => { if (!localStorage.getItem("toposync.locale")) localStorage.setItem("toposync.locale", "en"); });
});
test.afterEach(() => expect(fixture.unexpected).toEqual([]));

for (const theme of ["topo-day", "topo-night"]) {
  for (const width of [390, 768, 1440]) {
    test(`${theme} at ${width}px keeps sections separated and storage readable`, async ({ page }, info) => {
      const errors = [];
      page.on("pageerror", error => errors.push(error.message));
      await page.addInitScript(theme => localStorage.setItem("toposync.theme", theme), theme);
      await page.setViewportSize({ width, height: width === 390 ? 844 : 1024 });
      await openPipelineEditor(page);
      await expect(page.locator(".pipelinesStorageLayerRow")).toHaveCount(2);
      await expect(page.locator(".pipelinesConnectionControls .pipelinesAlertRow")).toBeVisible();
      await expect(page.getByRole("button", { name: "Validate", exact: true })).toBeEnabled();
      await expect(page.getByText("Loading telemetry…", { exact: true })).toBeHidden();
      const geometry = await page.evaluate(() => {
        const boxes = [...document.querySelector(".pipelinesAdvancedContent").children].map(e => e.getBoundingClientRect());
        const storage = document.querySelector(".pipelinesStorageCard");
        const layer = document.querySelector(".pipelinesStorageLayerRow");
        return {
          gaps: boxes.slice(1).map((box, i) => box.top - boxes[i].bottom),
          overflow: document.querySelector(".pipelinesEditor").scrollWidth - document.querySelector(".pipelinesEditor").clientWidth,
          storageBackground: getComputedStyle(storage).backgroundColor,
          cardBackground: getComputedStyle(document.querySelector(".pipelinesAdvancedContent > .card")).backgroundColor,
          layerBackground: getComputedStyle(layer).backgroundColor,
          padding: parseFloat(getComputedStyle(storage).paddingLeft),
        };
      });
      expect(geometry.gaps.every(gap => gap >= (width <= 960 ? 16 : 24))).toBe(true);
      expect(geometry.overflow).toBeLessThanOrEqual(1);
      expect(geometry.storageBackground).toBe(geometry.cardBackground);
      expect(geometry.layerBackground).toBe("rgba(0, 0, 0, 0)");
      expect(geometry.padding).toBeGreaterThanOrEqual(16);
      await page.screenshot({ path: info.outputPath("header.png") });
      await page.locator(".pipelinesStorageCard").scrollIntoViewIfNeeded();
      await expect(page.locator("#pipeline-storage-limit-gib")).toBeVisible();
      await page.screenshot({ path: info.outputPath("storage.png") });
      const screenshot = await page.screenshot();
      const contrast = await page.evaluate(async base64 => {
        const image = new Image();
        image.src = `data:image/png;base64,${base64}`;
        await image.decode();
        const canvas = document.createElement("canvas");
        canvas.width = image.width;
        canvas.height = image.height;
        const context = canvas.getContext("2d");
        context.drawImage(image, 0, 0);
        const luminance = rgb => rgb.map(value => value / 255).map(value => value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4)
          .reduce((sum, value, i) => sum + value * [0.2126, 0.7152, 0.0722][i], 0);
        return [".pipelinesStorageTitle", ".pipelinesStorageCard .pipelinesStepHint", ".pipelinesStorageLayerName", ".pipelinesStorageLayerMeta", ".pipelinesStorageLimitField > span"].map(selector => {
          const element = document.querySelector(selector);
          const surface = element.closest(".pipelinesStorageLayerRow") || element.closest(".pipelinesStorageCard");
          const box = surface.getBoundingClientRect();
          const y = Math.max(1, Math.min(innerHeight - 1, box.top + 20));
          const background = [...context.getImageData(Math.round((box.left + 8) * devicePixelRatio), Math.round(y * devicePixelRatio), 1, 1).data].slice(0, 3);
          const color = getComputedStyle(element).color.match(/[\d.]+/g).map(Number);
          const foreground = color.slice(0, 3).map((value, i) => value * (color[3] ?? 1) + background[i] * (1 - (color[3] ?? 1)));
          const [light, dark] = [luminance(foreground), luminance(background)].sort((a, b) => b - a);
          return { selector, ratio: (light + 0.05) / (dark + 0.05) };
        });
      }, screenshot.toString("base64"));
      for (const pair of contrast) expect(pair.ratio, pair.selector).toBeGreaterThanOrEqual(4.5);
      await info.attach("layout-and-contrast", { body: JSON.stringify({ geometry, contrast }, null, 2), contentType: "application/json" });
      expect(errors).toEqual([]);
    });
  }
}

test("keyboard disclosure keeps activation available and hidden content out of Tab order", async ({ page }) => {
  await openPipelineEditor(page);
  const summary = page.locator(".pipelinesAdvancedEditor > summary");
  await summary.focus();
  await page.keyboard.press("Space");
  await expect(page.locator(".pipelinesAdvancedContent")).toBeHidden();
  await expect(page.locator("#pipeline-enabled")).toBeVisible();
  await page.keyboard.press("Tab");
  expect(await page.locator(".pipelinesAdvancedContent").evaluate(e => e.contains(document.activeElement))).toBe(false);
  await summary.focus();
  await page.keyboard.press("Space");
  await expect(page.locator("#pipeline-processing-server")).toBeVisible();
  await page.locator("#pipeline-enabled").focus();
  await expect(page.locator("#pipeline-enabled")).toHaveCSS("outline-style", "solid");
  await page.keyboard.press("Space");
  await expect(page.locator("#pipeline-enabled")).toBeChecked();
  expect(fixture.saves).toHaveLength(0);
});

test("Portuguese at 200 percent zoom keeps actions and long storage labels inside the editor", async ({ page }, info) => {
  await page.addInitScript(() => {
    localStorage.setItem("toposync.locale", "pt-BR");
    localStorage.setItem("toposync.theme", "topo-day");
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await openPipelineEditor(page);
  await page.evaluate(() => { document.documentElement.style.zoom = "2"; });
  await expect(page.getByRole("button", { name: "Salvar", exact: true })).toBeVisible();
  await page.locator(".pipelinesStorageCard").scrollIntoViewIfNeeded();
  await expect(page.getByRole("button", { name: "Limpar agora", exact: true })).toBeVisible();
  expect(await page.locator(".pipelinesEditor").evaluate(e => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: info.outputPath("portuguese-zoom-200.png") });
});

test("storage loading and empty states do not remove the budget or actions", async ({ page }) => {
  let release;
  fixture.storageWait = new Promise(resolve => { release = resolve; });
  fixture.pipeline.graph.nodes = [];
  fixture.pipeline.graph.edges = [];
  fixture.storage.layers = [];
  await page.goto("/settings/pipelines/layout_fixture");
  const storage = page.locator(".pipelinesStorageCard");
  await expect(storage.getByText("Loading…", { exact: true })).toBeVisible();
  await expect(storage.locator("#pipeline-storage-limit-gib")).toBeVisible();
  release();
  await expect(storage.getByText("Loading…", { exact: true })).toBeHidden();
  await expect(storage).toContainText("No stored files yet.");
  await expect(storage.getByRole("button", { name: "Clean now", exact: true })).toBeEnabled();
});

for (const theme of ["topo-day", "topo-night"]) {
  test(`${theme} preserves the shared storage metrics inside the node inspector`, async ({ page }, info) => {
    await page.addInitScript(theme => localStorage.setItem("toposync.theme", theme), theme);
    await openPipelineEditor(page);
    await page.locator('.react-flow__node[data-id="store"]').click();
    const inline = page.locator(".pipelinesStorageInlinePanel");
    await expect(inline).toBeVisible();
    await expect(inline).toContainText("1.00 MB");
    await inline.scrollIntoViewIfNeeded();
    await page.screenshot({ path: info.outputPath("inspector.png") });
  });
}

test("activation and storage budget remain draft edits until save and survive reload", async ({ page }) => {
  await openPipelineEditor(page);
  const originalNodes = structuredClone(fixture.pipeline.graph.nodes);
  await page.locator("#pipeline-enabled").check();
  await page.locator("#pipeline-storage-limit-gib").fill("6.25");
  await page.locator("#pipeline-storage-limit-gib").press("Tab");
  expect(fixture.saves).toHaveLength(0);
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => fixture.saves.length).toBe(1);
  expect(fixture.saves[0].enabled).toBe(true);
  expect(fixture.saves[0].graph.limits.storage_max_bytes).toBe(6.25 * 1024 ** 3);
  expect(fixture.saves[0].graph.nodes.map(n => n.id)).toEqual(originalNodes.map(n => n.id));
  await page.reload();
  await expect(page.locator("#pipeline-enabled")).toBeChecked();
  await expect(page.locator("#pipeline-storage-limit-gib")).toHaveValue("6.25");
  fixture.saveError = true;
  await page.locator("#pipeline-enabled").uncheck();
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("Save rejected");
  await expect(page.locator("#pipeline-enabled")).not.toBeChecked();
  expect(fixture.pipeline.enabled).toBe(true);
});

test("generated pipelines retain read-only activation, budget and cleanup", async ({ page }) => {
  await openPipelineEditor(page, "implicit__fixture");
  for (const selector of ["#pipeline-enabled", "#pipeline-storage-limit-gib"]) await expect(page.locator(selector)).toBeDisabled();
  await expect(page.getByRole("button", { name: "Save", exact: true })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Clean now", exact: true })).toBeDisabled();
});

test("storage handles warnings, errors, empty data and confirmed cleanup without real files", async ({ page }) => {
  fixture.storage.over_limit = true;
  fixture.storage.free_bytes = 0;
  await openPipelineEditor(page);
  const storage = page.locator(".pipelinesStorageCard");
  await expect(storage.locator(".isWarn.pipelinesStorageNotice")).toBeVisible();
  await expect(storage.locator(".isDanger.pipelinesStorageNotice")).toBeVisible();
  const clean = storage.getByRole("button", { name: "Clean now", exact: true });
  page.once("dialog", dialog => dialog.dismiss());
  await clean.click();
  expect(fixture.cleanups).toHaveLength(0);
  fixture.cleanupError = true;
  page.once("dialog", dialog => dialog.accept());
  await clean.click();
  await expect(storage).toContainText("Cleanup rejected");
  expect(fixture.cleanups).toEqual(["true"]);
  await expect(storage.locator(".pipelinesStorageLayerRow")).toHaveCount(2);
  fixture.cleanupError = false;
  page.once("dialog", dialog => dialog.accept());
  await clean.click();
  await expect(storage.locator(".pipelinesStorageUsageText")).toContainText("0 B");
  fixture.storageError = true;
  await storage.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect(storage).toContainText("Storage unavailable");
});

test("saving waits for the observation recipe to resolve on the selected server", async ({ page }) => {
  fixture.pipeline.graph.nodes = fixture.pipeline.graph.nodes.slice(0, 1);
  fixture.pipeline.graph.edges = [];
  await openPipelineEditor(page);
  let releaseCatalog;
  const pending = new Promise(resolve => { releaseCatalog = resolve; });
  await page.route("**/api/processing-servers/local/status", async route => {
    await pending;
    await route.fulfill({ json: { ok: true, status: { vision: { task_catalogs: {
      detection: { items: [] }, pose: { items: [] },
    } } } } });
  });
  try {
    await page.getByRole("button", { name: "Add node", exact: true }).click();
    await page.locator(".pipelineExperimental summary").click();
    await page.locator(".pipelineTopologyPaletteList").getByRole("button", { name: /Observe pose and gestures/ }).click();
    await expect(page.getByRole("button", { name: "Save", exact: true })).toBeDisabled();
    expect(fixture.saves).toHaveLength(0);
  } finally {
    releaseCatalog();
  }
  await expect(page.getByRole("button", { name: "Prepare models" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Save", exact: true })).toBeEnabled();
});


async function installGestureRecipeFixture(page, handOverrides = {}) {
  const operators = ["camera.source", "vision.detect", "vision.pose_estimate", "vision.track", "vision.gesture_recognize", "camera.person_ground_estimate", "camera.pointing_target", "core.notify"];
  await page.route("**/api/pipelines/operators", route => route.fulfill({ json: {
    operators: operators.map(id => ({ id, description: id, defaults: {}, config_schema: {}, capabilities: [],
      inputs: id === "camera.source" ? [] : [{ name: "in", type: "frame" }],
      outputs: [{ name: "out", type: "frame" }], share_strategy: "never" })),
  } }));
  const ready = { availability: "available", artifact_exists: true };
  const hand = { ...ready, model_id: "mediapipe_hand_21", display_name: "Hand 21", install_supported: true,
    compatible_provider_ids: ["cpu"], ...handOverrides };
  const installs = [];
  await page.route("**/api/processing-servers/local/vision/models/mediapipe_hand_21/install", async route => {
    installs.push(route.request().postDataJSON());
    Object.assign(hand, ready);
    await route.fulfill({ json: { ok: true } });
  });
  await page.route("**/api/processing-servers/local/status", route => route.fulfill({ json: {
    ok: true, status: { vision: { task_catalogs: {
      detection: { items: [{ ...ready, model_id: "detector", classes: { source: "coco80" } }] },
      pose: { items: [{ ...ready, model_id: "mediapipe_pose_33" }] },
      palm_detection: { items: [{ ...ready, model_id: "mediapipe_palm_detection" }] },
      hand_landmarks: { items: [hand] },
    } } },
  } }));
  return installs;
}

for (const existing of [false, true]) {
  test("palm wave recipe " + (existing ? "preserves a slower source and explains its limit" : "sets a new source to 12 fps"), async ({ page }) => {
    const source = fixture.pipeline.graph.nodes[0];
    source.config.fps = 4;
    fixture.pipeline.graph.nodes = existing ? [source] : [];
    fixture.pipeline.graph.edges = [];
    await installGestureRecipeFixture(page);
    await openPipelineEditor(page);
    await page.getByRole("button", { name: "Add node", exact: true }).click();
    await page.locator(".pipelineExperimental summary").click();
    await page.getByLabel("Estimate hands for wave recognition").check();
    await page.getByRole("button", { name: /Observe pose and gestures/ }).click();
    if (existing) await expect(page.getByText(/camera rate is too low for palm waves/)).toBeVisible();
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => fixture.saves.length).toBe(1);
    const nodes = fixture.saves[0].graph.nodes;
    expect(nodes.find(node => node.operator === "camera.source").config.fps).toBe(existing ? 4 : 12);
    expect(nodes.find(node => node.operator === "vision.pose_estimate").config.estimate_hands).toBe(true);
  });
}

for (const scenario of ["body", "install", "repair"]) {
  test("incomplete palm catalog requires an explicit choice: " + scenario, async ({ page }, info) => {
    fixture.pipeline.graph.nodes = [];
    fixture.pipeline.graph.edges = [];
    const installs = await installGestureRecipeFixture(page, {
      availability: scenario === "repair" ? "incompatible" : "manifest_only", artifact_exists: scenario === "repair",
    });
    await openPipelineEditor(page);
    await page.getByRole("button", { name: "Add node", exact: true }).click();
    await page.locator(".pipelineExperimental summary").click();
    await page.getByLabel("Estimate hands for wave recognition").check();
    await page.getByRole("button", { name: /Observe pose and gestures/ }).click();
    await expect(page.getByText("Body pose is ready. Palm waves require two models.", { exact: false }).first()).toBeVisible();
    expect(fixture.saves).toEqual([]);
    expect(installs).toEqual([]);
    const status = page.locator(".pipelineTopologyActionError");
    await expect(status).toBeFocused();
    await expect(status).toBeInViewport();
    if (scenario === "repair") await page.screenshot({ path: info.outputPath("preparo-maos.png") });
    if (scenario === "body") {
      await page.getByRole("button", { name: "Continue with body pose only" }).click();
    } else {
      await page.getByRole("button", { name: /install.*Hand 21/i }).click();
      await expect.poll(() => installs).toEqual([{ force: scenario === "repair" }]);
      await page.getByRole("button", { name: "Check models and apply" }).click();
    }
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => fixture.saves.length).toBe(1);
    const node = fixture.saves[0].graph.nodes.find(n => n.operator === "vision.pose_estimate");
    expect(node.config.estimate_hands).toBe(scenario !== "body");
    await openPipelineEditor(page);
    await expect(page.locator("#pipeline-processing-server")).toHaveValue("local");
    await expect(page.locator(".pipelineTopologyNode")).toHaveCount(fixture.saves[0].graph.nodes.length);
  });
}

for (const locale of ["en", "pt-BR"]) {
  for (const width of [390, 1280]) {
    test("gesture recipe labels and keyboard at " + width + " in " + locale, async ({ page }, info) => {
      fixture.pipeline.graph.nodes = [];
      fixture.pipeline.graph.edges = [];
      await installGestureRecipeFixture(page);
      await page.setViewportSize({ width, height: width === 390 ? 844 : 880 });
      await openPipelineEditor(page);
      await page.evaluate(locale => localStorage.setItem("toposync.locale", locale), locale);
      await page.reload();
      await page.getByRole("button", { name: locale === "en" ? "Add node" : "Adicionar nó", exact: true }).click();
      await page.locator(".pipelineExperimental summary").click();
      const recipe = page.getByRole("group", { name: locale === "en" ? "Observe pose and gestures" : "Observar pose e gestos" });
      const hands = recipe.getByRole("checkbox").first();
      await recipe.locator("label").first().click();
      await expect(hands).toBeChecked();
      await hands.focus();
      await page.keyboard.press("Space");
      await expect(hands).not.toBeChecked();
      await page.keyboard.press("Tab");
      await expect(recipe.getByRole("checkbox")).toHaveCount(1);
      await expect(recipe.getByRole("button")).toBeFocused();
      await expect(recipe.locator("button span")).toBeVisible();
      expect(await recipe.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
      await page.screenshot({ path: info.outputPath("receita-" + locale + "-" + width + ".png") });
      await page.keyboard.press("Enter");
      await page.getByRole("button", { name: locale === "en" ? "Save" : "Salvar", exact: true }).click();
      await expect.poll(() => fixture.saves.length).toBe(1);
    });
  }
}

test("a failed catalog can be retried without losing the body-only choice", async ({ page }) => {
  fixture.pipeline.graph.nodes = [];
  fixture.pipeline.graph.edges = [];
  await installGestureRecipeFixture(page, { availability: "manifest_only", artifact_exists: false });
  await openPipelineEditor(page);
  await page.getByRole("button", { name: "Add node", exact: true }).click();
  await page.locator(".pipelineExperimental summary").click();
  await page.getByLabel("Estimate hands for wave recognition").check();
  await page.getByRole("button", { name: /Observe pose and gestures/ }).click();
  const url = "**/api/processing-servers/local/status";
  const offline = route => route.fulfill({ json: { ok: false, error: "offline" } });
  await page.route(url, offline);
  await page.getByRole("button", { name: "Continue with body pose only" }).click();
  await expect(page.getByRole("button", { name: "Try again" })).toBeVisible();
  await expect(page.getByRole("button", { name: /install.*Hand 21/i })).toHaveCount(0);
  await page.unroute(url, offline);
  await page.getByRole("button", { name: "Try again" }).click();
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => fixture.saves.length).toBe(1);
  expect(fixture.saves[0].graph.nodes.find(n => n.operator === "vision.pose_estimate").config.estimate_hands).toBe(false);
});

test("changing servers discards a late recipe catalog", async ({ page }) => {
  fixture.pipeline.graph.nodes = [];
  fixture.pipeline.graph.edges = [];
  await installGestureRecipeFixture(page);
  await page.route("**/api/processing-servers", route => route.fulfill({ json: { servers: [{ id: "local" }, { id: "remote" }] } }));
  await page.route("**/api/processing-servers/remote/status", route => route.fulfill({ json: { ok: true, status: {} } }));
  await openPipelineEditor(page);
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  let received;
  const started = new Promise(resolve => { received = resolve; });
  await page.route("**/api/processing-servers/local/status", async route => {
    received();
    await pending;
    await route.fallback();
  });
  try {
    await page.getByRole("button", { name: "Add node", exact: true }).click();
    await page.locator(".pipelineExperimental summary").click();
    await page.getByRole("button", { name: /Observe pose and gestures/ }).click();
    await started;
    await page.locator("#pipeline-processing-server").selectOption("remote");
  } finally {
    release();
  }
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => fixture.saves.length).toBe(1);
  expect(fixture.saves[0].processing_server_id).toBe("remote");
  expect(fixture.saves[0].graph.nodes).toEqual([]);
});
