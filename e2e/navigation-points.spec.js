const { test: base, expect } = require("@playwright/test");
const { randomUUID } = require("node:crypto");

// Run with source_panorama_browser_fixture.py on 8108 and the real app on 5178.
// Only /panorama/points* is mocked; acquisition, images, coverage and crop storage
// belong to the synthetic fixture. This suite never connects to a real camera.
const backend = "http://127.0.0.1:8108";
const cameraId = "source-panorama-synthetic-camera";
const sourceId = "synthetic-wide";
const resource = `/api/cameras/cameras/${cameraId}/sources/${sourceId}/panorama`;
const pointsPath = `${resource}/points`;
const fixturePath = "/api/__source_panorama_fixture";
const readyId = "a".repeat(32);
const unlocatedId = "b".repeat(32);
const draftId = "c".repeat(32);
const settingsPath = `/settings?panel=com.toposync.cameras&camera_id=${cameraId}&source_id=${sourceId}`;
const clone = value => structuredClone(value);
const input = ({ id, name, u, v, persistence }) => ({ id, name, u, v, persistence });

async function fixture(request, action) {
  const response = action ? await request.post(`${backend}${fixturePath}/${action}`) : await request.get(`${backend}${fixturePath}`);
  expect(response.ok()).toBeTruthy();
  const body = await response.json();
  expect(body.synthetic).toBe(true);
  return body;
}

async function sourceState(request) {
  const response = await request.get(`${backend}${resource}`);
  expect(response.ok()).toBeTruthy();
  return response.json();
}

async function createSyntheticPanorama(request) {
  // Verify the isolated fixture before the first write.
  await fixture(request);
  await fixture(request, "reset");
  const response = await request.post(`${backend}${resource}/jobs`, {
    data: { idempotency_key: randomUUID(), operation: "capture", recognize_presets: false },
  });
  expect(response.ok()).toBeTruthy();
  await expect.poll(async () => (await sourceState(request)).job?.status).toBe("ready");
  const { active } = await sourceState(request);
  expect(active).toBeTruthy();
  expect(active.quality.status).toBe("ready");
  expect(active.coverage_url).toBeTruthy();
  return active;
}

async function mockPoints(page, request, initialArtifact) {
  let artifact = clone(initialArtifact);
  const requests = [];
  const existing = (id, name, u, v, status) => ({
    id, name, display_name: name, u, v, status, persistence: "preset", origin: "camera_existing",
    ownership: "external", eligible: u !== null, reason: u === null ? "point_unlocated" : null,
    resource_present: true, source_supported: true,
  });
  const catalog = {
    revision: 11, source_id: sourceId, artifact_id: artifact.id, artifact_revision: artifact.revision,
    points: [existing(readyId, "Courtyard gate", .2, .35, "ready"), existing(unlocatedId, "Unlocated garage", null, null, "unlocated"),
      { id: draftId, name: "New walkway", display_name: "New walkway", u: .7, v: .6, persistence: "preset", status: "draft", origin: null,
        ownership: null, eligible: true, reason: null, resource_present: null, source_supported: true }],
    draft: null,
    inventory: { status: "current", error: null, nodes: [{ node_token: "synthetic-node", profile_tokens: ["synthetic-profile"],
      status: "current", stale: false, maximum_count: 8, used_count: 2, available_count: 6 }] },
    capabilities: { profile_token: "synthetic-profile", status: "announced", physical_validation: "not_performed",
      advertised: { advertisement: { presets: "announced", continuous: "announced", absolute: "not_announced" }, presets: { maximum_count: 8 } } },
    application: null, jobs: [],
  };
  catalog.draft = { revision: 7, binding_compatible: true, crop: clone(artifact.crop), points: catalog.points.filter(point => point.u !== null).map(input) };
  const writes = () => requests.filter(entry => entry.method !== "GET");
  await page.route(url => url.pathname === pointsPath || url.pathname.startsWith(`${pointsPath}/`), async route => {
    const incoming = route.request();
    const url = new URL(incoming.url());
    const suffix = url.pathname.slice(pointsPath.length);
    const method = incoming.method();
    const body = method === "GET" ? null : incoming.postDataJSON();
    requests.push({ method, suffix, refresh: url.searchParams.get("refresh"), body });
    if (method === "GET" && !suffix) {
      expect(url.searchParams.get("artifact_id")).toBe(artifact.id);
      expect(url.searchParams.get("revision")).toBe(String(artifact.revision));
      if (url.searchParams.get("refresh") === "true") catalog.revision += 1;
      return route.fulfill({ json: clone(catalog) });
    }
    if (method === "PUT" && !suffix) {
      expect(body.expected_revision).toBe(catalog.revision);
      expect(body.artifact_id).toBe(artifact.id);
      expect(body.revision).toBe(artifact.revision);
      for (const point of body.points) {
        expect(Object.keys(point).sort()).toEqual(["id", "name", "persistence", "u", "v"]);
        expect(point.id).toMatch(/^[a-f0-9]{32}$/);
      }
      catalog.points = body.points.map(point => {
        const previous = catalog.points.find(row => row.id === point.id);
        return { ...previous, ...point, display_name: point.name ?? previous?.display_name ?? "New point",
          status: previous?.status ?? "draft", origin: previous?.origin ?? null,
          eligible: point.u !== null, resource_present: previous?.resource_present ?? null, source_supported: true };
      });
      catalog.revision += 1;
      catalog.draft = { revision: catalog.draft.revision + 1, binding_compatible: true, crop: clone(body.crop), points: body.points.filter(point => point.u !== null).map(input) };
      return route.fulfill({ json: clone(catalog) });
    }
    if (method === "POST" && suffix === "/apply") {
      expect(body.expected_revision).toBe(catalog.revision);
      expect(body.expected_crop_revision).toBe(artifact.crop_revision);
      expect(body.idempotency_key).toBeTruthy();
      const previousRevision = artifact.crop_revision;
      // Keep the real fixture's source polling consistent with this mocked apply.
      const applied = await request.patch(`${backend}${resource}/crop`, { data: {
        artifact_id: artifact.id, expected_revision: artifact.crop_revision, crop: catalog.draft.crop,
      } });
      expect(applied.ok()).toBeTruthy();
      artifact = (await applied.json()).artifact;
      expect(artifact.crop_revision).toBe(previousRevision + 1);
      catalog.revision += 1;
      catalog.application = { id: "d".repeat(32), status: "applied", draft_revision: catalog.draft.revision,
        expected_crop_revision: previousRevision, applied_crop_revision: artifact.crop_revision,
        updated_at: Date.now() / 1000, error: null, retry_request: null };
      return route.fulfill({ json: { artifact: clone(artifact), catalog: clone(catalog), application: clone(catalog.application) } });
    }
    if (method === "POST" && suffix === "/jobs") {
      expect(body.expected_revision).toBe(catalog.revision);
      expect(body.kind).toBe("prepare");
      expect(catalog.application?.status).toBe("applied");
      expect(body.point_ids).toEqual(catalog.points.filter(point => ["draft", "pending"].includes(point.status)).map(point => point.id));
      const now = Date.now() / 1000;
      const job = { id: "e".repeat(32), revision: 1, camera_id: cameraId, source_id: sourceId, kind: "prepare",
        artifact_id: artifact.id, artifact_revision: artifact.revision,
        status: "running", phase: "aiming", physical_state: "moving", current_point_id: body.point_ids[0],
        created_at: now, updated_at: now, last_observation_at: now, error: null, idempotency_key: body.idempotency_key,
        counts: { pending: body.point_ids.length - 1, running: 1, ready: 0, failed: 0, unlocated: 0, interrupted: 0 },
        items: body.point_ids.map((point_id, index) => ({ point_id, status: index ? "pending" : "running", phase: index ? "pending" : "aiming", error: null })),
        can_stop: true, can_resume: false };
      catalog.jobs = [job];
      catalog.revision += 1;
      catalog.points = catalog.points.map(point => body.point_ids.includes(point.id) ? { ...point, status: "preparing" } : point);
      return route.fulfill({ json: { job: clone(job), revision: catalog.revision } });
    }
    const job = catalog.jobs[0];
    if (job && method === "GET" && suffix === `/jobs/${job.id}`) return route.fulfill({ json: { job: clone(job), revision: catalog.revision } });
    if (job && method === "POST" && suffix === `/jobs/${job.id}/stop`) {
      Object.assign(job, { revision: job.revision + 1, status: "interrupted", phase: "interrupted", physical_state: "stopped",
        can_stop: false, can_resume: true, updated_at: Date.now() / 1000, last_observation_at: Date.now() / 1000 });
      job.items = job.items.map(item => ({ ...item, status: "interrupted", phase: "interrupted" }));
      job.counts = { pending: 0, running: 0, ready: 0, failed: 0, unlocated: 0, interrupted: job.items.length };
      catalog.points = catalog.points.map(point => job.items.some(item => item.point_id === point.id) ? { ...point, status: "interrupted" } : point);
      catalog.revision += 1;
      return route.fulfill({ json: { job: clone(job), revision: catalog.revision } });
    }
    throw new Error(`Unexpected synthetic point request: ${method} ${suffix}`);
  });
  return { requests, writes, catalog, artifact: () => clone(artifact), removeDraft() {
    catalog.points = catalog.points.filter(point => point.id !== draftId);
    catalog.draft.points = catalog.draft.points.filter(point => point.id !== draftId);
  } };
}

const test = base.extend({
  points: async ({ page, request }, use) => {
    const artifact = await createSyntheticPanorama(request);
    const baseline = (await fixture(request)).events;
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.addInitScript(() => {
      localStorage.setItem("toposync.locale", "en");
      if (!localStorage.getItem("toposync.theme")) localStorage.setItem("toposync.theme", "topo-day");
    });
    const points = await mockPoints(page, request, artifact);
    await use(points);
    expect((await fixture(request)).events).toEqual(baseline);
    expect(errors).toEqual([]);
  },
});
// The loopback fixture is shared; reset/capture must not overlap between cases.
test.describe.configure({ mode: "default" });

async function openSection(page) {
  await page.goto(settingsPath);
  const section = page.getByTestId("camera-source-panorama");
  await expect(section.locator('.sourcePanoramaImage[aria-label="Saved camera panorama"]')).toBeVisible();
  await expect(section.getByRole("button", { name: "Camera points and positions", exact: true })).toBeEnabled();
  return section;
}

async function openEditor(page, section = page.getByTestId("camera-source-panorama"), preparing = false) {
  await section.getByRole("button", { name: "Camera points and positions", exact: true }).click();
  const editor = page.getByTestId("panorama-crop-editor");
  await expect(editor).toBeVisible();
  if (preparing) await expect(editor.getByRole("button", { name: "Add point", exact: true })).toBeDisabled();
  else await expect(editor.getByRole("button", { name: "Add point", exact: true })).toBeEnabled();
  return editor;
}

async function closeEditor(page, editor) {
  await editor.getByRole("button", { name: "Close editor", exact: true }).first().click();
  await expect(page.getByTestId("panorama-crop-dialog")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Camera points and positions", exact: true })).toBeFocused();
}

test("opening and selecting points is read-only; camera inventory refresh is explicit", async ({ page, points }) => {
  const section = await openSection(page);
  expect(points.requests.filter(entry => entry.refresh === "true")).toHaveLength(0);
  const preview = section.locator('.sourcePanoramaImage[aria-label="Saved camera panorama"]');
  await expect(preview).toHaveAttribute("role", "group");
  const previewMarker = preview.getByRole("button", { name: "Courtyard gate · Return verified", exact: true });
  const toggle = section.getByRole("button", { name: "Show points", exact: true });
  await expect(toggle).toHaveAttribute("aria-pressed", "true");
  await toggle.click();
  await expect(previewMarker).toHaveCount(0);
  await section.screenshot({ path: test.info().outputPath("panorama-without-pins.png") });
  await toggle.click();
  await previewMarker.click();
  await section.screenshot({ path: test.info().outputPath("panorama-with-pins.png") });
  await expect(previewMarker).toHaveAttribute("aria-pressed", "true");
  expect(points.writes()).toEqual([]);
  const editor = await openEditor(page, section);
  await editor.getByRole("button", { name: /Unlocated garage.*Not yet located/ }).click();
  await expect(editor.getByLabel("Name (optional)", { exact: true })).toHaveValue("Unlocated garage");
  const marker = editor.getByRole("button", { name: "Courtyard gate · Return verified", exact: true });
  await marker.focus();
  await marker.press("Enter");
  await expect(marker).toHaveAttribute("aria-pressed", "true");
  expect(points.writes()).toEqual([]);
  await closeEditor(page, editor);
  await section.locator("summary").filter({ hasText: /^Saved navigation points$/ }).click();
  await section.getByRole("button", { name: "Read camera presets", exact: true }).click();
  await expect.poll(() => points.requests.filter(entry => entry.refresh === "true").length).toBe(1);
  expect(points.writes()).toEqual([]);
});

test("another panorama preparation is explained without resuming its points or hiding recovery", async ({ page, points }, testInfo) => {
  const now = Date.now() / 1000;
  const job = { id: "f".repeat(32), revision: 1, camera_id: cameraId, source_id: sourceId, kind: "recognize",
    artifact_id: "0".repeat(32), artifact_revision: 1, status: "partial", phase: "complete", physical_state: "stopped",
    current_point_id: null, created_at: now, updated_at: now, last_observation_at: now, error: null,
    counts: { pending: 0, running: 0, ready: 0, failed: 0, unlocated: 1, interrupted: 0 },
    items: [{ point_id: unlocatedId, status: "unlocated", phase: "complete", error: null }],
    can_stop: false, can_resume: true };
  points.catalog.jobs = [job];
  const section = await openSection(page);
  const progress = section.getByTestId("panorama-point-job");
  const notice = progress.getByText("This preparation belongs to another panorama or an earlier version. Open the corresponding image to review its points and resume preparation.", { exact: true });
  for (const width of [1440, 375]) {
    await page.setViewportSize({ width, height: 1000 });
    await expect(notice).toBeVisible();
    await expect(progress.getByRole("button", { name: "Resume pending points", exact: true })).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await progress.scrollIntoViewIfNeeded();
    await testInfo.attach(`preparation-context-${width}`, { body: await progress.screenshot(), contentType: "image/png" });
  }
  Object.assign(job, { artifact_id: points.catalog.artifact_id, artifact_revision: points.catalog.artifact_revision, revision: 2 });
  points.catalog.revision += 1;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(notice).toHaveCount(0);
  await expect(progress.getByRole("button", { name: "Resume pending points", exact: true })).toBeEnabled();
  Object.assign(job, { artifact_id: "0".repeat(32), status: "recovery_required", recovery: { state: "returning" }, revision: 3 });
  points.catalog.revision += 1;
  await page.reload();
  await expect(notice).toBeVisible();
  await expect(progress.getByRole("button", { name: "Return camera to the starting view", exact: true })).toBeEnabled();
  expect(points.writes()).toEqual([]);
});

for (const status of ["failed", "interrupted"]) test(`recognition ${status} before a point job remains visible without discarding the panorama`, async ({ page, points, request }, testInfo) => {
  const source = await sourceState(request);
  source.job.recognize_presets = true;
  source.job.preset_recognition = { status, reason: status === "failed" ? "preset_recognition_failed" : "process_interrupted",
    artifact_id: source.active.id, artifact_revision: source.active.revision };
  await page.route(url => url.pathname === resource, route => route.fulfill({ json: source }));
  const writes = [];
  page.on("request", incoming => {
    if (incoming.method() !== "GET" && new URL(incoming.url()).pathname.startsWith(resource)) writes.push(incoming.url());
  });
  for (const [locale, width, expected] of [
    ["en", 1440, status === "failed"
      ? "Preset mapping could not be completed. Your panorama is saved. You can try mapping again from this configuration."
      : "Preset mapping was interrupted. Your panorama is saved. You can start mapping again from this configuration."],
    ["pt-BR", 375, status === "failed"
      ? "Não foi possível concluir o mapeamento dos presets. A panorâmica está salva. Você pode tentar mapear novamente nesta configuração."
      : "O mapeamento dos presets foi interrompido. A panorâmica está salva. Você pode iniciar o mapeamento novamente nesta configuração."],
  ]) {
    await page.setViewportSize({ width, height: 1000 });
    await page.addInitScript(value => localStorage.setItem("toposync.locale", value), locale);
    await page.goto(settingsPath);
    const section = page.getByTestId("camera-source-panorama");
    const notice = section.getByText(expected, { exact: true });
    await expect(notice).toBeVisible();
    await expect(notice).toHaveAttribute("role", "status");
    await expect(section.locator(".sourcePanoramaImage")).toBeVisible();
    await expect(section.getByTestId("panorama-point-job")).toHaveCount(0);
    expect(await section.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    await notice.scrollIntoViewIfNeeded();
    await testInfo.attach(`recognition-${status}-${locale}`, { body: await page.screenshot(), contentType: "image/png" });
  }
  expect(writes).toEqual([]);
  expect(points.writes()).toEqual([]);
});

test("combined recognition shows one progress panel and publishes located pins before a partial result", async ({ page, points, request }, testInfo) => {
  const source = await sourceState(request);
  const now = Date.now() / 1000;
  const outsideId = "d".repeat(32);
  points.catalog.points.push({ ...points.catalog.points.find(point => point.id === unlocatedId),
    id: outsideId, name: "Outside view", display_name: "Outside view" });
  const job = { id: "f".repeat(32), revision: 1, camera_id: cameraId, source_id: sourceId, kind: "recognize",
    artifact_id: points.catalog.artifact_id, artifact_revision: points.catalog.artifact_revision,
    status: "running", phase: "visiting", physical_state: "moving", current_point_id: unlocatedId,
    created_at: now, updated_at: now, last_observation_at: now, error: null,
    counts: { pending: 1, running: 1, ready: 1, failed: 0, unlocated: 0, interrupted: 0 },
    items: [{ point_id: readyId, status: "ready", phase: "completed", error: null },
      { point_id: unlocatedId, status: "running", phase: "visiting", error: null },
      { point_id: outsideId, status: "pending", phase: "pending", error: null }],
    can_stop: true, can_resume: false };
  points.catalog.jobs = [job];
  Object.assign(source.job, { status: "preparing", phase: "recognizing_presets", recognize_presets: true,
    physical_state: "moving", preset_recognition: { status: "running", progress: job,
      artifact_id: source.active.id, artifact_revision: source.active.revision } });
  await page.route(url => url.pathname === resource, route => route.fulfill({ json: source }));
  await page.goto(settingsPath);
  const section = page.getByTestId("camera-source-panorama");
  const preview = section.locator('.sourcePanoramaImage[aria-label="Saved camera panorama"]');
  const progress = section.getByTestId("panorama-point-job");
  await expect(preview).toBeVisible();
  await expect(progress).toHaveCount(1);
  await expect(progress.getByText("Moving to the existing preset", { exact: true })).toBeVisible();
  await expect(progress.getByRole("status").filter({ hasText: /1 of 3 points verified.*Unlocated garage/ })).toBeVisible();
  await expect(progress.getByRole("button", { name: "Stop preparation", exact: true })).toBeEnabled();
  await expect(preview.locator(".sourcePanoramaPointMarker")).toHaveCount(2);
  const stop = progress.getByRole("button", { name: "Stop preparation", exact: true });
  await stop.focus();
  await progress.evaluate(element => {
    window.pointStatusChanges = [];
    new MutationObserver(records => {
      for (const record of records) {
        const target = record.target.nodeType === Node.ELEMENT_NODE ? record.target : record.target.parentElement;
        const status = target.closest('[role="status"]');
        if (status) window.pointStatusChanges.push(status.textContent);
      }
    }).observe(element, { subtree: true, childList: true, characterData: true });
  });
  const clock = progress.getByText(/^Time in this run:/);
  await page.screenshot({ path: testInfo.outputPath("recognition-running.png") });
  const elapsed = await clock.textContent();
  const observation = progress.getByText(/^Last physical observation:/);
  const previousObservation = await observation.textContent();
  job.last_observation_at += 2;
  job.revision += 1;
  points.catalog.revision += 1;
  await expect(clock).not.toHaveText(elapsed);
  await expect(observation).not.toHaveText(previousObservation);
  expect(await page.evaluate(() => window.pointStatusChanges)).toEqual([]);
  Object.assign(points.catalog.points.find(point => point.id === unlocatedId), {
    u: .5, v: .4, status: "ready", eligible: true, reason: null,
  });
  Object.assign(job, { revision: 3, phase: "visiting", physical_state: "moving", current_point_id: outsideId });
  job.items[1] = { point_id: unlocatedId, status: "ready", phase: "completed", error: null };
  job.items[2] = { point_id: outsideId, status: "running", phase: "visiting", error: null };
  job.counts.pending = 0;
  job.counts.ready = 2;
  points.catalog.revision += 1;
  const located = preview.getByRole("button", { name: "Unlocated garage · Return verified", exact: true });
  await expect(located).toBeVisible();
  await expect(progress).toHaveAttribute("data-state", "running");
  await expect(progress.getByRole("status").filter({ hasText: /2 of 3 points verified.*Outside view/ })).toBeVisible();
  await expect(stop).toBeFocused();
  await expect.poll(() => page.evaluate(() => window.pointStatusChanges.join("\n"))).toMatch(/2 of 3 points verified.*Outside view/);
  const cdp = await page.context().newCDPSession(page);
  const { nodes } = await cdp.send("Accessibility.getFullAXTree");
  const countText = nodes.find(node => node.role?.value === "StaticText" && node.name?.value.startsWith("2 of 3 points verified"));
  const announcement = nodes.find(node => node.nodeId === countText?.parentId);
  expect(announcement?.role?.value).toBe("status");
  const properties = Object.fromEntries(announcement.properties.map(property => [property.name, property.value.value]));
  expect(properties).toMatchObject({ live: "polite", atomic: true });
  await testInfo.attach("point-progress-accessibility", { body: JSON.stringify({ announcement, countText }), contentType: "application/json" });
  await cdp.detach();
  await expect(progress).toHaveCount(1);
  Object.assign(job, { revision: 4, status: "partial", phase: "complete", physical_state: "stopped",
    current_point_id: null, can_stop: false, can_resume: true, updated_at: Date.now() / 1000 });
  job.items[2] = { point_id: outsideId, status: "failed", phase: "failed", error: "point_unlocated" };
  job.counts.running = 0;
  job.counts.failed = 1;
  Object.assign(source.job, { status: "ready", phase: "complete", physical_state: "stopped" });
  source.job.preset_recognition.status = "partial";
  points.catalog.revision += 1;
  await expect(progress).toHaveAttribute("data-state", "partial");
  await expect(progress.getByText("Some points still need preparation", { exact: true })).toBeVisible();
  await expect(progress.getByText("State when this preparation ended: Camera stop confirmed", { exact: true })).toBeVisible();
  await expect(progress.locator("details")).toHaveJSProperty("open", true);
  await expect(progress.getByRole("listitem").filter({ hasText: "Outside view" })).toContainText("Preparation failed");
  await expect(located).toBeVisible();
  await progress.scrollIntoViewIfNeeded();
  await testInfo.attach("recognition-partial-progress", { body: await page.screenshot(), contentType: "image/png" });
  const editor = await openEditor(page, section);
  await expect(editor.getByRole("button", { name: "Unlocated garage · Return verified", exact: true })).toBeVisible();
  await closeEditor(page, editor);
  await openSection(page);
  await expect(progress).toHaveCount(1);
  await expect(progress).toHaveAttribute("data-state", "partial");
  await expect(located).toBeVisible();
  expect(points.writes()).toEqual([]);
});

test.describe("touch editing", () => {
  test.use({ hasTouch: true, viewport: { width: 375, height: 1000 } });
  test("dragging does not add a pin; deliberate tap, point drag and undo remain a draft", async ({ page, points }, testInfo) => {
    const editor = await openEditor(page, await openSection(page));
    await editor.getByRole("button", { name: "Navigation points", exact: true }).tap();
    const stage = editor.getByRole("group", { name: "Panorama navigation points", exact: true });
    await stage.scrollIntoViewIfNeeded();
    const bounds = await stage.boundingBox();
    expect(bounds).toBeTruthy();
    const start = { x: bounds.x + bounds.width * .4, y: bounds.y + bounds.height * .5 };
    const end = { x: start.x + 40, y: start.y + 12 };
    const session = await page.context().newCDPSession(page);
    const drag = async (from, to) => {
      await session.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ ...from, id: 1 }] });
      for (let step = 1; step <= 5; step++) await session.send("Input.dispatchTouchEvent", {
        type: "touchMove", touchPoints: [{ x: from.x + (to.x - from.x) * step / 5, y: from.y + (to.y - from.y) * step / 5, id: 1 }],
      });
      await session.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
    };
    const markers = stage.locator(".sourcePanoramaPointMarker");
    await expect(markers).toHaveCount(2);
    await drag(start, end);
    await expect(markers).toHaveCount(2);
    await page.touchscreen.tap(start.x, start.y);
    await expect(markers).toHaveCount(3);
    const added = stage.locator('.sourcePanoramaPointMarker[aria-pressed="true"]');
    const originalStyle = await added.getAttribute("style");
    const position = await added.boundingBox();
    const center = { x: position.x + position.width / 2, y: position.y + position.height / 2 };
    await drag(center, { x: center.x + 30, y: center.y });
    await expect(added).not.toHaveAttribute("style", originalStyle);
    await expect(markers).toHaveCount(3);
    await editor.getByRole("button", { name: "Undo", exact: true }).tap();
    await expect(added).toHaveAttribute("style", originalStyle);
    await editor.getByRole("button", { name: "Move view", exact: true }).tap();
    await editor.getByRole("button", { name: "Magnify image", exact: true }).tap();
    const canvas = editor.locator(".sourcePanoramaCropStage");
    await canvas.scrollIntoViewIfNeeded();
    const viewport = await editor.locator(".sourcePanoramaCropViewport").boundingBox();
    const middle = { x: viewport.x + viewport.width / 2, y: viewport.y + viewport.height / 2 };
    const beforePan = await canvas.boundingBox();
    await drag(middle, { x: middle.x + 30, y: middle.y });
    await expect.poll(async () => Math.abs((await canvas.boundingBox()).x - beforePan.x)).toBeGreaterThan(4);
    await expect(canvas.locator(".sourcePanoramaPointMarker")).toHaveCount(3);
    await editor.getByRole("button", { name: "Draw an area", exact: true }).tap();
    await canvas.scrollIntoViewIfNeeded();
    const area = await canvas.boundingBox();
    await drag({ x: area.x + area.width * .3, y: area.y + area.height * .3 },
      { x: area.x + area.width * .6, y: area.y + area.height * .7 });
    await expect(canvas.locator(".sourcePanoramaSelection")).not.toHaveAttribute("style", /width: 100%/);
    await expect(canvas.locator(".sourcePanoramaPointMarker")).toHaveCount(3);
    await editor.getByRole("button", { name: "Undo", exact: true }).tap();
    await editor.getByRole("button", { name: "Navigation points", exact: true }).tap();
    await expect(added).toHaveAttribute("style", originalStyle);
    expect(points.writes()).toEqual([]);
    await testInfo.attach("touch-point-draft", { body: await page.screenshot(), contentType: "image/png" });
    await editor.getByRole("button", { name: "Save draft", exact: true }).tap();
    await expect.poll(() => points.writes().map(entry => `${entry.method} ${entry.suffix}`)).toEqual(["PUT "]);
    const saved = points.writes()[0].body.points.filter(point => ![readyId, unlocatedId, draftId].includes(point.id));
    expect(saved).toHaveLength(1);
    expect(saved[0].u).toBeCloseTo(.4, 2);
    expect(saved[0].v).toBeCloseTo(.5, 2);
    await session.detach();
  });
});

test("renaming an unlocated preset and adding a keyboard pin saves only a draft", async ({ page, points }) => {
  const editor = await openEditor(page, await openSection(page));
  await editor.getByRole("button", { name: /Unlocated garage.*Not yet located/ }).click();
  await editor.getByLabel("Name (optional)", { exact: true }).fill("Garage entrance");
  await editor.getByRole("button", { name: "Add point", exact: true }).click();
  const stage = editor.getByRole("group", { name: "Panorama navigation points", exact: true });
  await expect(stage).toBeFocused();
  await stage.press("ArrowRight");
  await stage.press("Enter");
  await editor.getByLabel("Name (optional)", { exact: true }).fill("Keyboard destination");
  expect(points.writes()).toEqual([]);
  await editor.getByRole("button", { name: "Save draft", exact: true }).click();
  await expect.poll(() => points.writes().length).toBe(1);
  await expect(editor.getByRole("button", { name: "Save draft", exact: true })).toBeEnabled();
  const saved = points.writes()[0];
  expect([saved.method, saved.suffix]).toEqual(["PUT", ""]);
  expect(saved.body.points.find(point => point.id === unlocatedId)).toEqual({ id: unlocatedId, name: "Garage entrance", u: null, v: null, persistence: "preset" });
  const added = saved.body.points.find(point => point.name === "Keyboard destination");
  expect(added.u).toBeGreaterThan(.5);
  expect(added.v).toBe(.5);
  await closeEditor(page, editor);
  const reopened = await openEditor(page);
  await expect(reopened.getByRole("button", { name: /Garage entrance.*Not yet located/ })).toBeVisible();
  await expect(reopened.getByRole("button", { name: "Keyboard destination · To prepare", exact: true })).toBeVisible();
  expect(points.writes().map(entry => entry.suffix)).toEqual([""]);
});

test("Prepare saves, applies and starts one job; close and reload retain progress and Stop remains available", async ({ page, points }) => {
  let editor = await openEditor(page, await openSection(page));
  await editor.locator(".sourcePanoramaPointRow").filter({ hasText: "New walkway" }).click();
  await editor.getByLabel("Name (optional)", { exact: true }).fill("Prepared walkway");
  await editor.getByRole("button", { name: /^Prepare 1 point/ }).click();
  await expect.poll(() => points.writes().map(entry => `${entry.method} ${entry.suffix}`)).toEqual(["PUT ", "POST /apply", "POST /jobs"]);
  await expect(editor.getByTestId("panorama-point-job")).toHaveAttribute("data-state", "running");
  await expect(editor.getByText("Camera movement observed", { exact: true })).toBeVisible();
  await expect(editor.getByRole("button", { name: "Add point", exact: true })).toBeDisabled();
  await closeEditor(page, editor);
  await expect(page.getByTestId("panorama-point-job")).toHaveAttribute("data-state", "running");
  await openSection(page); // A new React tree must recover the persisted mock job.
  editor = await openEditor(page, undefined, true);
  await expect(editor.getByTestId("panorama-point-job")).toHaveAttribute("data-state", "running");
  await editor.getByRole("button", { name: "Stop preparation", exact: true }).first().click();
  await expect(editor.getByTestId("panorama-point-job")).toHaveAttribute("data-state", "interrupted");
  await expect(editor.getByText("State when this preparation ended: Camera stop confirmed", { exact: true })).toBeVisible();
  expect(points.writes().filter(entry => entry.suffix === "/jobs")).toHaveLength(1);
  expect(points.writes().filter(entry => entry.suffix.endsWith("/stop"))).toHaveLength(1);
});

test("an area-only change applies the configuration without scheduling a point job", async ({ page, points }) => {
  points.removeDraft();
  const editor = await openEditor(page, await openSection(page));
  await editor.getByText("Adjust selection without dragging", { exact: true }).click();
  await editor.getByRole("button", { name: "Narrower", exact: true }).click();
  await editor.getByRole("button", { name: "Apply configuration", exact: true }).click();
  await expect.poll(() => points.writes().map(entry => `${entry.method} ${entry.suffix}`)).toEqual(["PUT ", "POST /apply"]);
  await expect(editor.getByRole("button", { name: "Apply configuration", exact: true })).toBeEnabled();
  expect(points.artifact().crop.u_width).toBeLessThan(1);
  expect(points.catalog.jobs).toEqual([]);
  await closeEditor(page, editor);
});

for (const theme of ["topo-day", "topo-night"]) for (const width of [375, 768, 1440]) {
  test(`point editor keeps focus and usable layout at ${width}px in ${theme}`, async ({ page, points }, testInfo) => {
    await page.setViewportSize({ width, height: 1000 });
    await page.addInitScript(value => localStorage.setItem("toposync.theme", value), theme);
    const section = await openSection(page);
    expect(await page.evaluate(() => localStorage.getItem("toposync.theme"))).toBe(theme);
    const editor = await openEditor(page, section);
    const area = editor.getByRole("button", { name: "Draw an area", exact: true });
    await expect(area).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(editor.getByRole("button", { name: "Navigation points", exact: true })).toBeFocused();
    await page.keyboard.press("Enter");
    const marker = editor.getByRole("button", { name: "Courtyard gate · Return verified", exact: true });
    await marker.scrollIntoViewIfNeeded();
    await expect(marker).toBeInViewport();
    await testInfo.attach(`navigation-points-panorama-${width}-${theme}`, { body: await page.screenshot(), contentType: "image/png" });
    await editor.getByRole("button", { name: /Unlocated garage.*Not yet located/ }).click();
    await editor.getByLabel("Name (optional)", { exact: true }).focus();
    await expect(editor.getByLabel("Name (optional)", { exact: true })).toBeFocused();
    const layout = await editor.evaluate(element => {
      const dialog = element.closest("dialog");
      const rectangle = dialog.getBoundingClientRect();
      return { left: rectangle.left, right: rectangle.right, overflow: dialog.scrollWidth - dialog.clientWidth,
        editorOverflow: element.scrollWidth - element.clientWidth, pageOverflow: document.documentElement.scrollWidth - innerWidth };
    });
    expect(layout.left).toBeGreaterThanOrEqual(-1);
    expect(layout.right).toBeLessThanOrEqual(width + 1);
    expect(layout.overflow).toBeLessThanOrEqual(1);
    expect(layout.editorOverflow).toBeLessThanOrEqual(1);
    expect(layout.pageOverflow).toBeLessThanOrEqual(1);
    const undersized = await editor.locator("button:visible").evaluateAll(elements => elements.filter(element => {
      const rectangle = element.getBoundingClientRect();
      return rectangle.width < 43.9 || rectangle.height < 43.9;
    }).map(element => element.getAttribute("aria-label") || element.textContent));
    expect(undersized).toEqual([]);
    await testInfo.attach(`navigation-points-${width}-${theme}`, { body: await page.screenshot(), contentType: "image/png" });
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("panorama-crop-dialog")).toHaveCount(0);
    await expect(section.getByRole("button", { name: "Camera points and positions", exact: true })).toBeFocused();
    expect(points.writes()).toEqual([]);
  });
}
