const assert = require("node:assert/strict");
const { test, before, after } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const typescript = require("typescript");
const { chromium } = require("playwright");

let browser;
before(async () => { browser = await chromium.launch({ headless: true }); });
after(async () => { await browser?.close(); });

// Real editor and DOM events; the viewport has fixed geometry and callbacks replace transport.
async function editor(options = {}) {
  const context = await browser.newContext();
  await context.route("**/*", (route) => route.abort());
  const page = await context.newPage();
  if (options.focus) {
    await page.clock.install();
    await page.setViewportSize({ width: 375, height: 740 });
    page.setDefaultTimeout(3500);
  }
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.setContent('<div id="root"></div>');
  if (options.preview || options.styled) {
    const source = typescript.transpileModule(fs.readFileSync(path.join(__dirname, "../src/settings/cameraSourcePanoramaStyles.ts"), "utf8"), {
      compilerOptions: { module: typescript.ModuleKind.CommonJS },
    }).outputText;
    const module = { exports: {} };
    new Function("exports", source)(module.exports);
    await page.addStyleTag({ content: module.exports.cameraSourcePanoramaStyles });
  }
  for (const name of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), `umd/${name}.development.js`) });
  }
  const modules = {};
  for (const name of ["PanoramaCropEditor", "PanoramaPointList", "panoramaEditor", "panoramaCrop", "CameraNavigationPointsPanel", "navigationPoints", "sourcePanoramaTranslations", "usePanoramaEventFocus"]) {
    const extension = (name.startsWith("Panorama") || name === "CameraNavigationPointsPanel") ? "tsx" : "ts";
    modules[`./${name}`] = typescript.transpileModule(fs.readFileSync(path.join(__dirname, `../src/settings/${name}.${extension}`), "utf8"), {
      compilerOptions: { module: typescript.ModuleKind.CommonJS, target: typescript.ScriptTarget.ES2022, jsx: typescript.JsxEmit.React, esModuleInterop: true },
    }).outputText;
  }
  await page.evaluate(({ modules, options }) => {
    const cache = { react: React, "react-dom": ReactDOM, "@toposync/plugin-api": { resolveToposyncUrl: (url) => url } };
    if (options.focus) {
      window.requests = [];
      window.focusReply = { devices: [options.focus] };
      cache["@toposync/plugin-api"].requestJson = async (url, init) => {
        window.requests.push([init.method || "GET", "/ingress" + url]);
        if (window.focusReply.denied) throw Object.assign(new Error("Access denied"), { status: 403 });
        return { generated_at: Date.now() / 1000, ...structuredClone(window.focusReply) };
      };
    }
    const load = (name) => {
      if (cache[name]) return cache[name];
      if (!modules[name]) throw new Error(`Unexpected editor dependency: ${name}`);
      const module = { exports: {} };
      new Function("require", "module", "exports", modules[name])(load, module, module.exports);
      return cache[name] = module.exports;
    };
    const Editor = options.panel ? load("./CameraNavigationPointsPanel").CameraNavigationPointsPanel : load("./PanoramaCropEditor")[options.preview ? "PanoramaImage" : "PanoramaCropEditor"];
    const ui = { NavigableViewport: ({ children, className }) => React.createElement("div", { className, style: options.focus
      ? { width: "100%", height: 180 } : { width: 800, height: 400 } }, children) };
    window.calls = { save: [], apply: [], prepare: [], stop: 0, close: 0 };
    if (options.deletion) calls.delete = [];
    const root = ReactDOM.createRoot(document.getElementById("root"));
    const points = options.points ?? [{ id: "a".repeat(32), name: "Existing", u: .2, v: .2, persistence: "preset", status: "ready", origin: "camera_existing" }];
    let props = {
      ui,
      showEventFocus: Boolean(options.focus),
      artifact: {
        camera_id: "front", source_id: "wide", geometry_digest: "c".repeat(64), stale: false,
        id: "b".repeat(32), revision: 1, crop_revision: 1, projection: "equirectangular", width: 800, height: 400, crop: null,
        image_url: `data:image/svg+xml,${encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="800" height="400"><rect width="800" height="400" fill="gray"/></svg>')}`,
      },
      crop: options.crop, label: "Panorama preview", errorLabel: "Image unavailable",
      busy: false, contextLabel: options.language ? "Frente · Wide" : "Editor test",
      text: (key, parameters = {}) => {
        const label = options.language ? load("./sourcePanoramaTranslations").sourcePanoramaTranslations[options.language][`ext.cameras.source_panorama.${key}`] ?? key : key;
        return label.replace(/\{\{(\w+)\}\}/g, (match, name) => parameters[name] ?? match);
      }, locale: options.language ?? "en", points,
      coverage: options.coverage === null ? null : { width: 8, height: 4, data: new Uint8Array(32).fill(255) },
      presetCapacity: options.presetCapacity ?? null,
      persistenceOptions: options.persistenceOptions ?? ["preset"],
      onSave: async (crop, points) => {
        calls.save.push(structuredClone({ crop, points }));
        if (options.rejectSave) throw new Error("Simulated connection failure");
        return true;
      },
      onPrepare: async (crop, points) => {
        calls.prepare.push(structuredClone({ crop, points }));
        if (options.deferPreparation) return new Promise((resolve) => { window.finishPreparation = resolve; });
        return true;
      },
      onApply: async (crop, points) => {
        calls.apply.push(structuredClone({ crop, points }));
        return true;
      },
      onStopPreparation: () => { calls.stop += 1; },
      onClose: () => { calls.close += 1; root.unmount(); },
      onDeletePoints: options.deletion ? async (identifiers) => {
        calls.delete.push(identifiers);
        if (options.deferDeletion) return new Promise((resolve) => { window.finishDeletion = resolve; });
        return options.partialDeletion ? identifiers.slice(0, 1) : identifiers;
      } : undefined,
    };
    if (options.panel) {
      calls.refresh = 0;
      calls.recognize = 0;
      props = { ...props, catalog: { capabilities: {}, inventory: { status: "current" }, points },
        diagnostic: (code) => code, onRefresh: () => { calls.refresh += 1; }, onRecognize: () => { calls.recognize += 1; } };
    }
    window.updateEditor = (next) => { props = { ...props, ...next }; root.render(React.createElement(Editor, props)); };
    window.updateArtifact = (next) => updateEditor({ artifact: { ...props.artifact, ...next } });
    updateEditor({});
  }, { modules, options });
  await page.locator(options.panel ? '[data-testid="panorama-point-catalog"]' : options.preview ? ".sourcePanoramaPreviewViewport" : '[data-testid="panorama-crop-editor"]').waitFor();
  return { page, close: async () => { await context.close(); assert.deepEqual(errors, [], "editor has no uncaught browser errors"); } };
}

test("a full camera still allows applying the area with a pending preset without movement", async () => {
  const draft = { id: "a".repeat(32), name: "Gate", u: .5, v: .5, persistence: "preset", status: "draft" };
  const { page, close } = await editor({ points: [draft], presetCapacity: 0 });
  try {
    const apply = page.getByRole("button", { name: "points_apply_configuration", exact: true });
    assert.equal(await apply.count(), 1);
    assert.equal(await apply.isEnabled(), true);
    assert.equal(await page.getByRole("button", { name: "prepare_point", exact: true }).isDisabled(), true);
    await apply.click();
    await page.waitForFunction(() => calls.apply.length === 1);
    assert.deepEqual(await page.evaluate(() => calls.apply[0].points), [draft]);
    assert.deepEqual(await page.evaluate(() => calls.prepare), []);
  } finally { await close(); }
});

test("deleting existing points requires confirmation and cancel restores focus without a write", async () => {
  const { page, close } = await editor({ deletion: true });
  try {
    const trigger = page.getByRole("button", { name: "points_delete_all", exact: true });
    await trigger.click();
    await page.getByRole("group", { name: "points_delete_confirmation", exact: true }).waitFor();
    assert.deepEqual(await page.evaluate(() => calls.delete), []);
    assert.equal(await page.getByRole("button", { name: "points_delete_cancel", exact: true }).evaluate((element) => element === document.activeElement), true);
    await page.keyboard.press("Escape");
    assert.equal(await page.getByRole("group", { name: "points_delete_confirmation", exact: true }).count(), 0);
    await page.waitForFunction(() => document.activeElement?.textContent?.trim() === "points_delete_all");
    assert.equal(await trigger.evaluate((element) => element === document.activeElement), true);
    assert.deepEqual(await page.evaluate(() => calls.delete), []);
  } finally { await close(); }
});

test("bulk deletion blocks duplicate submission and removes only confirmed points", async () => {
  const points = [
    { id: "a".repeat(32), name: "First", u: .2, v: .2, persistence: "preset", status: "ready", resource_present: true },
    { id: "b".repeat(32), name: "Second", u: .4, v: .4, persistence: "preset", status: "ready", resource_present: true },
  ];
  const { page, close } = await editor({ deletion: true, deferDeletion: true, points });
  try {
    await page.getByRole("button", { name: "points_delete_all", exact: true }).click();
    await page.getByRole("button", { name: "points_delete_confirm", exact: true }).click();
    assert.equal(await page.getByRole("button", { name: "points_deleting", exact: true }).isDisabled(), true);
    assert.equal(await page.getByRole("button", { name: "points_delete_cancel", exact: true }).isDisabled(), true);
    await page.keyboard.press("Escape");
    assert.equal(await page.getByRole("group", { name: "points_delete_confirmation", exact: true }).count(), 1);
    assert.deepEqual(await page.evaluate(() => calls.delete), [points.map((point) => point.id)]);
    await page.evaluate(() => finishDeletion(["a".repeat(32)]));
    await page.getByText("points_delete_partial", { exact: true }).waitFor();
    assert.equal(await page.locator(".sourcePanoramaPointMarker").count(), 1);
    assert.equal(await page.locator(".sourcePanoramaPointRow").count(), 1);
    assert.equal(await page.locator(".sourcePanoramaPointRow").innerText().then((text) => text.includes("Second")), true);
  } finally { await close(); }
});

test("an unlocated preset can be deleted individually and replaced with a new draft", async () => {
  const points = [{ id: "a".repeat(32), name: "Outside", u: null, v: null, persistence: "preset", status: "unlocated", resource_present: true }];
  const { page, close } = await editor({ deletion: true, points });
  try {
    await page.locator(".sourcePanoramaPointRow").click();
    await page.getByRole("button", { name: "point_delete", exact: true }).click();
    await page.getByRole("button", { name: "points_delete_confirm", exact: true }).click();
    await page.getByText("points_deleted", { exact: true }).waitFor();
    assert.equal(await page.locator(".sourcePanoramaPointRow").count(), 0);
    assert.deepEqual(await page.evaluate(() => calls.delete), [[points[0].id]]);
    assert.equal(await page.getByRole("button", { name: "point_add", exact: true }).isEnabled(), true);
    assert.equal(await page.getByText("points_empty", { exact: true }).count(), 1);
  } finally { await close(); }
});

test("Portuguese deletion confirmation stays readable at narrow and wide widths", async () => {
  const points = [{ id: "a".repeat(32), name: "Entrada da rua", u: .2, v: .2, persistence: "preset", status: "ready", resource_present: true }];
  const { page, close } = await editor({ deletion: true, styled: true, language: "pt-BR", points });
  try {
    await page.getByRole("button", { name: "Excluir todos os pontos…", exact: true }).click();
    for (const width of [1440, 375]) {
      await page.setViewportSize({ width, height: 1000 });
      const confirmation = page.getByRole("group", { name: "Excluir pontos de navegação?", exact: true });
      await confirmation.scrollIntoViewIfNeeded();
      assert.match(await confirmation.innerText(), /mesmo se foi criada em outro aplicativo/);
      assert.match(await confirmation.innerText(), /Frente · Wide/);
      assert.match(await confirmation.innerText(), /1 ponto selecionado/);
      assert.match(await confirmation.innerText(), /Uma posição vinculada será excluída da câmera/);
      assert.equal(await confirmation.evaluate((element) => element.scrollWidth <= element.clientWidth + 1), true);
      if (process.env.TOPOSYNC_TEST_ARTIFACTS) await confirmation.screenshot({ path: path.join(process.env.TOPOSYNC_TEST_ARTIFACTS, `confirmacao-${width}.png`) });
    }
    assert.deepEqual(await page.evaluate(() => calls.delete), []);
  } finally { await close(); }
});

test("Enter on an existing marker selects it instead of placing the pending cursor or preparing", async () => {
  const { page, close } = await editor();
  try {
    await page.getByRole("button", { name: "point_add", exact: true }).click();
    const marker = page.locator(".sourcePanoramaPointMarker");
    await marker.focus();
    await page.keyboard.press("Enter");
    assert.equal(await marker.count(), 1, "selecting a marker must not create a draft");
    assert.equal(await marker.getAttribute("aria-pressed"), "true");
    await page.keyboard.press("Space");
    assert.equal(await marker.count(), 1);
    assert.deepEqual(await page.evaluate(() => calls), { save: [], apply: [], prepare: [], stop: 0, close: 0 });
  } finally { await close(); }
});

test("preparation is dispatched once and its editor remains stoppable and closable", async () => {
  const draft = { id: "c".repeat(32), name: "Gate", u: .6, v: .6, persistence: "preset", status: "draft", origin: null };
  const { page, close } = await editor({ points: [draft], deferPreparation: true });
  try {
    await page.locator(".sourcePanoramaPointRow").click();
    assert.equal(await page.evaluate(() => calls.prepare.length), 0);
    const prepare = page.getByRole("button", { name: "prepare_point", exact: true });
    await prepare.click();
    assert.equal(await prepare.count(), 0, "the active preparation replaces the start action with Stop");
    assert.equal(await page.evaluate(() => calls.prepare.length), 1);
    assert.deepEqual(await page.evaluate(() => calls.prepare[0].points), [draft]);
    await page.evaluate(() => updateEditor({ preparing: true, busy: true }));
    await page.getByRole("button", { name: "points_job_stop", exact: true }).click();
    assert.equal(await page.evaluate(() => calls.stop), 1);
    const closeButton = page.getByRole("button", { name: "close_editor", exact: true }).first();
    assert.equal(await closeButton.isEnabled(), true);
    await closeButton.click();
    assert.equal(await page.getByTestId("panorama-crop-dialog").count(), 0);
    assert.equal(await page.evaluate(() => calls.close), 1);
    await page.evaluate(() => finishPreparation(true));
  } finally { await close(); }
});

test("failed Save preserves the edited name, shows an error and protects unsaved changes on close", async () => {
  const { page, close } = await editor({ points: [], rejectSave: true });
  try {
    await page.getByRole("button", { name: "point_add", exact: true }).click();
    await page.keyboard.press("Enter");
    await page.getByRole("textbox", { name: "point_name", exact: true }).fill("Portão");
    await page.getByRole("button", { name: "save_draft", exact: true }).click();
    await page.getByText("point_save_failed", { exact: true }).waitFor();
    assert.equal(await page.getByRole("textbox", { name: "point_name", exact: true }).inputValue(), "Portão");
    assert.equal(await page.evaluate(() => calls.save.length), 1);
    assert.equal(await page.evaluate(() => calls.prepare.length), 0);
    await page.getByRole("button", { name: "close_editor", exact: true }).first().click();
    await page.getByText("unsaved_points", { exact: true }).waitFor();
    assert.equal(await page.evaluate(() => calls.close), 0);
    await page.getByRole("button", { name: "continue_editing", exact: true }).click();
    assert.equal(await page.getByRole("textbox", { name: "point_name", exact: true }).inputValue(), "Portão");
  } finally { await close(); }
});

test("an unlocated preset can be renamed and saved without coverage, while placement stays disabled", async () => {
  const preset = { id: "d".repeat(32), name: "Entrada", u: null, v: null, persistence: "preset", status: "unlocated", origin: "camera_existing" };
  const { page, close } = await editor({ points: [preset], coverage: null });
  try {
    assert.equal(await page.getByRole("button", { name: "point_add", exact: true }).isDisabled(), true);
    assert.equal(await page.locator(".sourcePanoramaPointMarker").count(), 0, "unknown coordinates must not produce a guessed marker");
    await page.locator(".sourcePanoramaPointRow").click();
    const name = page.getByRole("textbox", { name: "point_name", exact: true });
    assert.equal(await name.isEnabled(), true);
    await name.fill("Entrada da garagem");
    await page.getByRole("button", { name: "save_draft", exact: true }).click();
    await page.waitForFunction(() => calls.save.length === 1);
    assert.deepEqual(await page.evaluate(() => calls.save[0].points), [{ ...preset, name: "Entrada da garagem" }]);
    assert.equal(await name.inputValue(), "Entrada da garagem");
    assert.deepEqual(await page.evaluate(() => ({ apply: calls.apply, prepare: calls.prepare, stop: calls.stop })), { apply: [], prepare: [], stop: 0 });
  } finally { await close(); }
});

test("a missing preset is identified without inventing a location or moving the camera", async () => {
  const preset = { id: "d".repeat(32), name: "Removed", u: null, v: null, persistence: "preset", status: "unlocated", origin: "camera_existing", resource_present: false };
  const { page, close } = await editor({ points: [preset], coverage: null });
  try {
    await page.locator(".sourcePanoramaPointRow").getByText("point_preset_missing", { exact: true }).waitFor();
    assert.equal(await page.locator(".sourcePanoramaPointMarker").count(), 0);
    assert.deepEqual(await page.evaluate(() => calls.prepare), []);
  } finally { await close(); }
});

test("full preset capacity blocks preparation until the draft explicitly changes to absolute position", async () => {
  const draft = { id: "e".repeat(32), name: "Portão", u: .6, v: .6, persistence: "preset", status: "draft", origin: null };
  const { page, close } = await editor({ points: [draft], presetCapacity: 0, persistenceOptions: ["preset", "absolute"] });
  try {
    const prepare = page.getByRole("button", { name: "prepare_point", exact: true });
    assert.equal(await prepare.isDisabled(), true);
    await page.getByText("points_capacity_full", { exact: true }).waitFor();
    await prepare.evaluate((button) => button.click());
    assert.equal(await page.evaluate(() => calls.prepare.length), 0, "capacity must be enforced by the action control");
    await page.locator(".sourcePanoramaPointRow").click();
    await page.getByRole("combobox", { name: "point_persistence", exact: true }).selectOption("absolute");
    assert.equal(await prepare.isEnabled(), true);
    assert.equal(await page.getByText("points_capacity_full", { exact: true }).count(), 0);
    await prepare.click();
    await page.waitForFunction(() => calls.prepare.length === 1);
    assert.deepEqual(await page.evaluate(() => calls.prepare[0].points), [{ ...draft, persistence: "absolute" }]);
    assert.equal(await page.evaluate(() => calls.apply.length), 0);
  } finally { await close(); }
});

test("a visual draft offers Apply configuration and never dispatches physical preparation", async () => {
  const draft = { id: "f".repeat(32), name: "Referência visual", u: .4, v: .6, persistence: "visual", status: "draft", origin: null };
  const { page, close } = await editor({ points: [draft], persistenceOptions: ["visual"] });
  try {
    assert.equal(await page.getByRole("button", { name: /^prepare_points?$/ }).count(), 0);
    const apply = page.getByRole("button", { name: "points_apply_configuration", exact: true });
    assert.equal(await apply.isEnabled(), true);
    await apply.click();
    await page.waitForFunction(() => calls.apply.length === 1);
    assert.deepEqual(await page.evaluate(() => calls.apply[0].points), [draft]);
    assert.deepEqual(await page.evaluate(() => ({ save: calls.save, prepare: calls.prepare, stop: calls.stop })), { save: [], prepare: [], stop: 0 });
    assert.equal(await page.getByRole("button", { name: /^prepare_points?$/ }).count(), 0);
  } finally { await close(); }
});

test("unknown capabilities block new points instead of silently saving a visual destination", async () => {
  const { page, close } = await editor({ points: [], persistenceOptions: [] });
  try {
    assert.equal(await page.getByRole("button", { name: "point_add", exact: true }).isDisabled(), true);
    await page.getByRole("button", { name: "points_title", exact: true }).click();
    await page.locator(".sourcePanoramaCropStage").click({ position: { x: 300, y: 160 } });
    assert.equal(await page.locator(".sourcePanoramaPointMarker").count(), 0);
    await page.getByText("points_capability_refresh", { exact: true }).waitFor();
    assert.equal(await page.evaluate(() => calls.prepare.length), 0);
  } finally { await close(); }
});

test("fourteen new presets remain preparable after ten points have already been verified", async () => {
  const points = Array.from({ length: 24 }, (_, index) => ({ id: index.toString(16).padStart(32, "0"), name: `P${index + 1}`,
    u: .2 + index * .02, v: .5, persistence: "preset", status: index < 10 ? "ready" : "draft", resource_present: index < 10 ? true : null }));
  const { page, close } = await editor({ points, language: "pt-BR", presetCapacity: 54, persistenceOptions: ["preset"] });
  try {
    const prepare = page.getByRole("button", { name: "Preparar 14 pontos", exact: true });
    assert.equal(await prepare.isEnabled(), true);
    assert.equal(await page.locator(".sourcePanoramaPointMarker.is-ready").count(), 10);
    await prepare.click();
    await page.waitForFunction(() => calls.prepare.length === 1);
    assert.deepEqual(await page.evaluate(() => calls.prepare[0].points.slice(0, 10)), points.slice(0, 10));
  } finally { await close(); }
});


const focus = {
  active_event_key: "event:A", state: "FOCUSED", paused: false,
  event_focus: {
    event_key: "event:A", event_id: "A", subject_id: "person-2", stale: false,
    camera_id: "front", source_id: "wide", source_artifact_id: "b".repeat(32),
    source_artifact_revision: 1, geometry_digest: "c".repeat(64), last_confirmed_at: 1700000000,
    panorama_point: { x: 1, y: 0 },
  },
};

test("event focus crosses the seam passively and stays tied to the active event and revision", async () => {
  const { page, close } = await editor({ preview: true, language: "pt-BR", focus, points: [],
    crop: { u_start: .9, u_width: .2, v_start: 0, v_height: 1 } });
  try {
    const marker = page.locator(".sourcePanoramaEventFocus");
    const caption = page.locator(".sourcePanoramaEventCaption");
    await marker.waitFor();
    assert.deepEqual(await marker.evaluate(el => [el.style.left, el.style.top, getComputedStyle(el).pointerEvents]),
      ["50%", "0%", "none"]);
    assert.match(await caption.innerText(), /Foco por evento · A · person-2/);
    await page.evaluate(() => {
      const session = window.focusReply.devices[0];
      session.event_focus.stale = true;
      session.candidate_event_key = "event:B";
      session.event_focus.event_id = "A".repeat(120);
    });
    await page.clock.fastForward(2600);
    await page.getByText("Última posição confirmada").waitFor();
    assert.equal(await marker.getAttribute("data-stale"), "true");
    assert.equal(await caption.evaluate(el => el.scrollWidth <= el.clientWidth), true);
    await page.evaluate(() => updateArtifact({ revision: 2 }));
    await marker.waitFor({ state: "detached" });
    assert.equal(await caption.count(), 0);
    assert.deepEqual(await page.evaluate(() => [...new Set(requests.map(value => value.join(" ")))]),
      ["GET /ingress/api/ptz-attention/status"]);
  } finally { await close(); }
});

test("a mismatched or inaccessible observation never leaves a marker or subject on the panorama", async () => {
  const { page, close } = await editor({ preview: true, focus, points: [] });
  try {
    const marker = page.locator(".sourcePanoramaEventFocus");
    await marker.waitFor();
    for (const change of [{ event_key: "event:B" }, { geometry_digest: "d".repeat(64) },
      { source_id: "tele" }, { camera_id: "other" }, { source_artifact_id: "a".repeat(32) },
      { panorama_point: { x: 1.1, y: .2 } }]) {
      await page.evaluate(({ focus, change }) => {
        window.focusReply.devices = [{ ...focus, event_focus: { ...focus.event_focus, ...change } }];
      }, { focus, change });
      await page.clock.fastForward(2600);
      await marker.waitFor({ state: "detached" });
      assert.equal(await page.getByText(/person-2/).count(), 0);
      await page.evaluate(focus => { window.focusReply.devices = [focus]; }, focus);
      await page.clock.fastForward(2600);
      await marker.waitFor();
    }
    await page.evaluate(() => { window.focusReply.denied = true; });
    await page.clock.fastForward(2600);
    await marker.waitFor({ state: "detached" });
    const count = await page.evaluate(() => requests.length);
    await page.clock.fastForward(8000);
    assert.equal(await page.evaluate(() => requests.length), count);
    assert.equal(await page.getByText(/person-2/).count(), 0);
  } finally { await close(); }
});

test("main panorama shows centered points across its seam and selection never moves the camera", async () => {
  const { page, close } = await editor({ preview: true, crop: { u_start: .9, u_width: .2, v_start: .2, v_height: .4 }, points: [
    { id: "located", name: "Gate", u: .95, v: .3, status: "ready" },
    { id: "draft", name: "Draft", u: .05, v: .5, status: "draft" },
    { id: "outside", name: "Outside", u: .5, v: .3, status: "ready" },
    { id: "unknown", name: "Unknown", u: null, v: null, status: "unlocated" },
  ] });
  try {
    const markers = page.locator(".sourcePanoramaPointMarker");
    assert.equal(await markers.count(), 2);
    const positions = await markers.evaluateAll((nodes) => nodes.map((node) => [parseFloat(node.style.left), parseFloat(node.style.top)]));
    positions.forEach((position, index) => position.forEach((value) => assert.ok(Math.abs(value - (index ? 75 : 25)) < .00001)));
    await markers.first().click();
    assert.match(await page.getByRole("status").innerText(), /Gate.*point_ready/);
    await markers.nth(1).focus();
    await page.keyboard.press("Enter");
    assert.match(await page.getByRole("status").innerText(), /Draft.*point_draft/);
    assert.deepEqual(await page.evaluate(() => calls), { save: [], apply: [], prepare: [], stop: 0, close: 0 });
    await page.locator("summary").click();
    assert.equal(await page.locator(".sourcePanoramaPointRow").count(), 4);
    await page.locator(".sourcePanoramaPointRow").filter({ hasText: "Outside" }).click();
    assert.match(await page.getByRole("status").innerText(), /point_outside_view/);
    await page.locator(".sourcePanoramaPointRow").filter({ hasText: "Unknown" }).click();
    assert.match(await page.getByRole("status").innerText(), /point_unlocated/);
  } finally { await close(); }
});

test("main panorama filters invalid coordinates and follows the displayed crop", async () => {
  const { page, close } = await editor({ preview: true, points: [
    { id: "valid", name: "Gate", u: .2, v: .2, status: "ready" },
    { id: "invalid", name: "Invalid", u: 1.2, v: .2, status: "ready" },
  ] });
  try {
    assert.equal(await page.locator(".sourcePanoramaPointMarker").count(), 1);
    await page.evaluate(() => updateEditor({ crop: { u_start: .5, u_width: .2, v_start: .1, v_height: .5 } }));
    await page.waitForFunction(() => document.querySelectorAll(".sourcePanoramaPointMarker").length === 0);
  } finally { await close(); }
});


test("opening update choices and mapping explanation does not dispatch camera movement", async () => {
  const { page, close } = await editor({ panel: true, points: [
    { id: "existing", name: "Gate", u: null, v: null, status: "unlocated", resource_present: true, source_supported: true },
  ] });
  try {
    const recognize = page.getByRole("button", { name: "points_recognize", exact: true });
    assert.equal(await recognize.isVisible(), false);
    await page.locator("summary").filter({ hasText: "preparation_update" }).click();
    assert.equal(await recognize.isVisible(), false);
    await page.getByRole("button", { name: "points_inventory_refresh", exact: true }).click();
    assert.equal(await page.evaluate(() => calls.refresh), 1);
    assert.equal(await page.evaluate(() => calls.recognize), 0);
    await page.locator("summary").filter({ hasText: "points_mapping_review" }).focus();
    await page.keyboard.press("Enter");
    assert.equal(await recognize.isVisible(), true);
    assert.equal(await page.evaluate(() => calls.recognize), 0);
    await recognize.click();
    assert.equal(await page.evaluate(() => calls.recognize), 1);
  } finally { await close(); }
});

test("estimated preview marker stays distinct and selecting it never requests movement", async () => {
  const { page, close } = await editor({ preview: true, points: [
    { id: "estimated", name: "Estimated gate", u: .4, v: .3, persistence: "preset",
      status: "needs_revalidation", estimated: true, eligible: false, resource_present: true },
  ] });
  try {
    const marker = page.locator(".sourcePanoramaPointMarker.is-estimated");
    assert.equal(await marker.count(), 1);
    assert.match(await marker.getAttribute("aria-label"), /Estimated gate.*point_estimated/);
    assert.equal(await marker.locator("span").evaluate((node) => getComputedStyle(node).borderTopStyle), "dashed");
    await marker.click();
    assert.match(await page.getByRole("status").innerText(), /Estimated gate.*point_estimated/);
    await marker.focus();
    await page.keyboard.press("Enter");
    assert.deepEqual(await page.evaluate(() => calls), { save: [], apply: [], prepare: [], stop: 0, close: 0 });
  } finally { await close(); }
});
