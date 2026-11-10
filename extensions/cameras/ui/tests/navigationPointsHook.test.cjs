const assert = require("node:assert/strict");
const { test, before, after } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const typescript = require("typescript");
const { chromium } = require("playwright");

let browser;
before(async () => { browser = await chromium.launch({ headless: true }); });
after(async () => { await browser?.close(); });

async function fixture() {
  const context = await browser.newContext();
  await context.route("**/*", (route) => route.request().isNavigationRequest()
    ? route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }) : route.abort());
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto("http://navigation-points.test/");
  for (const name of ["react", "react-dom"]) await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), `umd/${name}.development.js`) });
  const modules = {};
  for (const name of ["useCameraNavigationPoints", "navigationPoints"]) modules[`./${name}`] = typescript.transpileModule(
    fs.readFileSync(path.join(__dirname, `../src/settings/${name}.ts`), "utf8"), {
      compilerOptions: { module: typescript.ModuleKind.CommonJS, target: typescript.ScriptTarget.ES2022 },
    }).outputText;
  await page.evaluate(({ modules }) => {
    window.calls = [];
    window.holds = {};
    window.failNext = {};
    window.resolvers = {};
    const cancelledKeys = new Set();
    window.artifact = { id: "artifact", revision: 3, crop_revision: 7 };
    window.crop = { u_start: 0, u_width: 1, v_start: 0, v_height: 1 };
    window.points = [{ id: "a".repeat(32), name: "Portão", u: .5, v: .5, persistence: "preset", origin: null, status: "draft" }];
    window.server = { revision: 1, artifact_id: "artifact", artifact_revision: 3, source_id: "source", points, draft: null, jobs: [], application: null };
    const copy = (value) => structuredClone(value);
    class RequestError extends Error { constructor(code, message, status) { super(message); this.code = code; this.status = status; } }
    const fail = (value) => { if (value === "network") throw new TypeError("Network unavailable"); throw new RequestError(value.code, value.code, value.status); };
    const transport = (name, arguments_, run) => {
      calls.push({ name, arguments: arguments_.map((argument) => argument instanceof AbortSignal ? "signal" : copy(argument)) });
      if (holds[name]) return new Promise((resolve, reject) => { resolvers[name] = { resolve: () => { try { resolve(run()); } catch (error) { reject(error); } }, reject }; });
      if (failNext[name]) { const error = failNext[name]; delete failNext[name]; return Promise.reject().catch(() => fail(error)); }
      return Promise.resolve(run());
    };
    window.release = (name) => { holds[name] = false; resolvers[name].resolve(); delete resolvers[name]; };
    const api = {
      CameraPanoramaRequestError: RequestError,
      fetchCameraNavigationPoints: (...args) => transport("catalog", args, () => copy(server)),
      deleteCameraNavigationPoints: (...args) => transport("delete", args, () => {
        const body = args[2];
        if (body.expected_revision !== server.revision) throw new RequestError("point_revision_conflict", "Conflict", 409);
        server.revision += 1;
        const removed_ids = body.point_ids.slice(0, 1);
        server.points = server.points.filter((point) => !removed_ids.includes(point.id));
        return { catalog: copy(server), removed_ids, failures: body.point_ids.slice(1).map((point_id) => ({ point_id, error: "point_deletion_unconfirmed" })) };
      }),
      saveCameraNavigationPointDraft: (...args) => transport("save", args, () => {
        const body = args[2];
        if (body.expected_revision !== server.revision) throw new RequestError("point_revision_conflict", "Conflict", 409);
        server.revision += 1;
        server.draft = { revision: server.revision, binding_compatible: true, crop: copy(body.crop), points: copy(body.points) };
        server.points = body.points.map((point) => ({ ...point, status: "draft", origin: null }));
        return copy(server);
      }),
      applyCameraNavigationPointDraft: (...args) => transport("apply", args, () => {
        const body = args[2];
        server.revision += 1;
        server.application = { id: "application-id", status: "applied", draft_revision: body.expected_revision, expected_crop_revision: body.expected_crop_revision, applied_crop_revision: body.expected_crop_revision + 1, updated_at: 100 };
        return { catalog: copy(server), artifact: { ...artifact, crop: copy(server.draft?.crop ?? crop), crop_revision: body.expected_crop_revision + 1 }, application: copy(server.application) };
      }),
      createCameraNavigationPointJob: (...args) => transport("create", args, () => {
        const body = args[2];
        if (cancelledKeys.has(body.idempotency_key)) throw new RequestError("point_interrupted", "Cancelled", 409);
        server.revision += 1;
        const job = { id: "job", idempotency_key: body.idempotency_key, revision: 1, camera_id: "camera", source_id: "source", kind: body.kind, status: "queued", physical_state: "unknown", phase: "queued", created_at: 10, updated_at: 10, can_stop: true, can_resume: false, items: body.point_ids.map((point_id) => ({ point_id, status: "pending", phase: "queued", error: null })), counts: { pending: body.point_ids.length, running: 0, ready: 0, failed: 0, unlocated: 0, interrupted: 0 } };
        server.jobs = [job];
        return { job: copy(job), revision: server.revision };
      }),
      fetchCameraNavigationPointJob: (...args) => transport("job", args, () => ({ job: copy(server.jobs[0]), revision: server.revision })),
      stopCameraNavigationPointRequest: (...args) => transport("stopRequest", args, () => {
        cancelledKeys.add(args[2]);
        const job = server.jobs.find((item) => item.idempotency_key === args[2]);
        if (job) Object.assign(job, { status: "stopping", revision: job.revision + 1, can_stop: true });
        server.revision += 1;
        return { cancelled: true, job: job ? copy(job) : null, revision: server.revision };
      }),
      operateCameraNavigationPointJob: (...args) => transport(args[3], args, () => {
        server.revision += 1;
        const job = { ...server.jobs[0], revision: server.jobs[0].revision + 1, status: args[3] === "stop" ? "stopping" : "running", can_stop: true, updated_at: 20 };
        server.jobs = [job];
        return { job: copy(job), revision: server.revision };
      }),
    };
    let key = 0;
    const cache = { react: React, "../api/camerasApi": api, "../parsing": { createUniqueId: () => `key-${++key}` } };
    const load = (name) => {
      if (cache[name]) return cache[name];
      const module = { exports: {} };
      new Function("require", "module", "exports", modules[name])(load, module, module.exports);
      return cache[name] = module.exports;
    };
    const useHook = load("./useCameraNavigationPoints").useCameraNavigationPoints;
    let root;
    window.appliedArtifacts = [];
    window.savedDrafts = [];
    function Harness() {
      window.hook = useHook("camera", "source", artifact, true, (next) => { artifact = next; appliedArtifacts.push(copy(next)); }, (next) => savedDrafts.push(copy(next)));
      return React.createElement("span", null, hook.loading ? "loading" : "loaded");
    }
    window.mount = () => { root = ReactDOM.createRoot(document.getElementById("root")); root.render(React.createElement(Harness)); };
    window.unmount = () => root.unmount();
    window.run = async (name, args = []) => { window.result = await hook[name](...args); };
    mount();
  }, { modules });
  await page.waitForFunction(() => hook.catalog?.revision === 1);
  return { page, close: async () => { await context.close(); assert.deepEqual(errors, [], "hook has no uncaught errors"); } };
}

test("deletion accepts the authoritative catalog and retains partial failure feedback", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(async () => { await run("deletePoints", [["a".repeat(32), "b".repeat(32)]]); });
    await page.waitForFunction(() => hook.catalog.points.length === 0 && hook.actionError?.code === "point_deletion_partial");
    const request = await page.evaluate(() => calls.find((call) => call.name === "delete").arguments[2]);
    assert.equal(request.delete_camera_presets, true);
    assert.equal(request.expected_revision, 1);
    assert.equal(request.artifact_id, "artifact");
    assert.deepEqual(await page.evaluate(() => result), ["a".repeat(32)]);
    assert.equal(await page.evaluate(() => savedDrafts.length), 1);
  } finally { await close(); }
});

test("deletion refuses a confirmation made against an older catalog", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(async () => { await run("deletePoints", [["a".repeat(32)], 0]); });
    await page.waitForFunction(() => hook.actionError?.code === "point_revision_conflict");
    assert.equal(await page.evaluate(() => calls.some((call) => call.name === "delete")), false);
    assert.equal(await page.evaluate(() => hook.catalog.points.length), 1);
  } finally { await close(); }
});

test("opening and explicit inventory refresh never act; prepare saves, applies and starts with successive revisions", async () => {
  const { page, close } = await fixture();
  try {
    assert.deepEqual(await page.evaluate(() => calls.map(({ name }) => name)), ["catalog"]);
    assert.equal(await page.evaluate(() => calls[0].arguments[4]), false);
    await page.evaluate(() => run("refreshInventory"));
    assert.equal(await page.evaluate(() => calls.filter(({ name }) => name === "catalog").some(({ arguments: args }) => args[4] === true)), true);
    await page.evaluate(() => run("prepare", [crop, points, 1]));
    const operations = await page.evaluate(() => calls.filter(({ name }) => ["save", "apply", "create"].includes(name)));
    assert.deepEqual(operations.map(({ name }) => name), ["save", "apply", "create"]);
    assert.deepEqual(operations.map(({ arguments: args }) => args[2].expected_revision), [1, 2, 3]);
    assert.equal(operations[1].arguments[2].expected_crop_revision, 7);
    assert.deepEqual(operations[2].arguments[2].point_ids, ["a".repeat(32)]);
    assert.equal(await page.evaluate(() => hook.latestJob.status), "queued");
  } finally { await close(); }
});

test("uncertain apply persists its exact request, survives reopening and retry never starts a job", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(async () => { failNext.apply = { code: "point_configuration_uncertain", status: 503 }; await run("prepare", [crop, points, 1]); });
    assert.equal(await page.evaluate(() => hook.actionError.code), "point_configuration_uncertain");
    const firstBody = await page.evaluate(() => calls.find(({ name }) => name === "apply").arguments[2]);
    assert.equal(await page.evaluate(() => calls.some(({ name }) => name === "create")), false);
    await page.evaluate(() => { unmount(); mount(); });
    await page.waitForFunction(() => hook.pendingRequest?.kind === "apply" && !hook.loading);
    assert.equal(await page.evaluate(() => calls.filter(({ name }) => name === "apply").length), 1);
    await page.evaluate(() => run("retryPending"));
    assert.deepEqual(await page.evaluate(() => calls.filter(({ name }) => name === "apply").map(({ arguments: args }) => args[2])), [firstBody, firstBody]);
    assert.equal(await page.evaluate(() => calls.some(({ name }) => name === "create")), false);
    assert.equal(await page.evaluate(() => hook.pendingRequest), null);
  } finally { await close(); }
});

test("pending recovery blocks a new physical job before saving or applying, while drafts and inventory remain available", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(async () => {
      server.jobs = [{ id: "recovery", revision: 1, status: "recovery_required", created_at: 10, updated_at: 20, can_resume: true, can_stop: false }];
      server.revision += 1;
      await run("refreshInventory");
    });
    await page.waitForFunction(() => hook.latestJob?.status === "recovery_required");
    for (const action of ["prepare", "recognize"]) {
      await page.evaluate(async (action) => { calls.length = 0; await run(action, action === "prepare" ? [crop, points] : []); }, action);
      assert.equal(await page.evaluate(() => hook.actionError?.code), "point_recovery_pending");
      assert.equal(await page.evaluate(() => calls.some(({ name }) => ["save", "apply", "create"].includes(name))), false);
    }
    await page.evaluate(() => run("saveDraft", [crop, points]));
    assert.equal(await page.evaluate(() => savedDrafts.length), 1);
    assert.equal(await page.evaluate(() => hook.actionError), null);
    await page.evaluate(() => run("refreshInventory"));
    assert.equal(await page.evaluate(() => calls.some(({ name }) => name === "create")), false);
  } finally { await close(); }
});

test("Stop during apply supersedes the chain and does not dispatch a physical job", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(() => { holds.apply = true; void run("prepare", [crop, points, 1]); });
    await page.waitForFunction(() => resolvers.apply);
    await page.evaluate(() => run("stop"));
    await page.evaluate(() => release("apply"));
    await page.waitForFunction(() => appliedArtifacts.length === 1);
    assert.equal(await page.evaluate(() => calls.some(({ name }) => name === "create")), false);
    assert.equal(await page.evaluate(() => hook.busy), null);
  } finally { await close(); }
});

test("Stop fences a delayed creation by request key before any job identifier exists", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(() => { holds.create = true; void run("prepare", [crop, points, 1]); });
    await page.waitForFunction(() => resolvers.create);
    await page.evaluate(() => run("stop"));
    assert.equal(await page.evaluate(() => hook.pendingRequest), null);
    assert.equal(await page.evaluate(() => calls.some(({ name }) => name === "stop")), false);
    assert.equal(await page.evaluate(() => calls.find(({ name }) => name === "stopRequest").arguments[2] === calls.find(({ name }) => name === "create").arguments[2].idempotency_key), true);
    await page.evaluate(() => release("create"));
    await page.waitForFunction(() => hook.busy === null);
    assert.deepEqual(await page.evaluate(() => server.jobs), []);
    assert.equal(await page.evaluate(() => hook.pendingRequest), null);
  } finally { await close(); }
});

test("known job is read before unavailable catalog and remains stoppable", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(() => run("prepare", [crop, points, 1]));
    await page.waitForFunction(() => !hook.loading && hook.latestJob?.id === "job");
    await page.evaluate(() => { calls.length = 0; failNext.catalog = { code: "source_panorama_unavailable", status: 404 }; hook.refresh(); });
    await page.waitForFunction(() => hook.connectionError?.code === "source_panorama_unavailable");
    assert.deepEqual(await page.evaluate(() => calls.slice(0, 2).map(({ name }) => name)), ["job", "catalog"]);
    await page.evaluate(() => run("stop"));
    assert.equal(await page.evaluate(() => hook.latestJob.status), "stopping");
    assert.equal(await page.evaluate(() => calls.filter(({ name }) => name === "stop").length), 1);
  } finally { await close(); }
});

test("deterministic conflict releases pending intent while preserving catalog and edited input", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(async () => { failNext.apply = { code: "point_configuration_superseded", status: 409 }; await run("apply", [crop, points, 1]); });
    assert.equal(await page.evaluate(() => hook.pendingRequest), null);
    assert.equal(await page.evaluate(() => hook.actionError.code), "point_configuration_superseded");
    assert.equal(await page.evaluate(() => hook.catalog.draft.points[0].name), "Portão");
    assert.equal(await page.evaluate(() => calls.some(({ name }) => name === "create")), false);
  } finally { await close(); }
});

test("late lower revisions cannot replace a confirmed job or newer catalog", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(() => run("prepare", [crop, points, 1]));
    await page.evaluate(() => run("stop"));
    await page.waitForFunction(() => hook.catalog?.revision === 5);
    await page.evaluate(() => { server.revision = 1; server.points = []; server.jobs[0] = { ...server.jobs[0], revision: 1, status: "queued" }; hook.refresh(); });
    await page.waitForFunction(() => calls.filter(({ name }) => name === "job").length >= 2);
    assert.equal(await page.evaluate(() => hook.latestJob.status), "stopping");
    assert.equal(await page.evaluate(() => hook.catalog.revision), 5);
    assert.equal(await page.evaluate(() => hook.catalog.points.length), 1);
  } finally { await close(); }
});

test("cached server application intent is recovered without automatically retrying", async () => {
  const { page, close } = await fixture();
  try {
    const body = { artifact_id: "artifact", revision: 3, expected_revision: 1, expected_crop_revision: 7, idempotency_key: "server-key" };
    await page.evaluate((body) => { server.application = { id: "intent", status: "uncertain", retry_request: body }; hook.refresh(); }, body);
    await page.waitForFunction(() => hook.pendingRequest?.body.idempotency_key === "server-key");
    assert.equal(await page.evaluate(() => calls.some(({ name }) => name === "apply")), false);
    await page.evaluate(() => run("retryPending"));
    assert.deepEqual(await page.evaluate(() => calls.find(({ name }) => name === "apply").arguments[2]), body);
    assert.equal(await page.evaluate(() => calls.some(({ name }) => name === "create")), false);
  } finally { await close(); }
});

test("saving an unlocated preset name is draft-only and does not require coordinates", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(() => run("saveDraft", [crop, [{ ...points[0], name: "Entrada existente", u: null, v: null }], 1]));
    assert.equal(await page.evaluate(() => hook.catalog.draft.points[0].u), null);
    assert.equal(await page.evaluate(() => hook.catalog.draft.points[0].name), "Entrada existente");
    assert.deepEqual(await page.evaluate(() => calls.filter(({ name }) => !["catalog", "job"].includes(name)).map(({ name }) => name)), ["save"]);
    await page.evaluate(() => run("saveDraft", [crop, points, 1]));
    assert.equal(await page.evaluate(() => hook.actionError.code), "point_revision_conflict");
    assert.equal(await page.evaluate(() => calls.filter(({ name }) => name === "save").length), 1);
  } finally { await close(); }
});

test("an uncertain Stop can be retried by key without repeating creation", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(async () => { failNext.create = "network"; await run("prepare", [crop, points, 1]); });
    await page.evaluate(() => { failNext.stopRequest = "network"; });
    await page.evaluate(() => run("stop"));
    assert.equal(await page.evaluate(() => hook.pendingRequest.stopRequested), true);
    assert.equal(await page.evaluate(() => calls.filter(({ name }) => name === "create").length), 1);
    await page.evaluate(() => {
      server.revision += 1;
      server.jobs = [{ id: "recovered-job", idempotency_key: hook.pendingRequest.body.idempotency_key, revision: 1, status: "running", can_stop: true, created_at: 1, updated_at: 1 }];
    });
    await page.evaluate(() => run("retryPending"));
    await page.waitForFunction(() => hook.latestJob?.status === "stopping");
    assert.equal(await page.evaluate(() => calls.filter(({ name }) => name === "stopRequest").length), 2);
    assert.equal(await page.evaluate(() => hook.pendingRequest), null);
  } finally { await close(); }
});

test("Stop supersedes a pending resume and addresses its late running revision", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(() => run("prepare", [crop, points, 1]));
    await page.evaluate(() => { server.revision += 1; server.jobs[0] = { ...server.jobs[0], revision: 2, status: "interrupted", can_stop: false, can_resume: true }; hook.refresh(); });
    await page.waitForFunction(() => hook.latestJob?.can_resume);
    await page.evaluate(() => { holds.resume = true; void run("resume"); });
    await page.waitForFunction(() => resolvers.resume);
    await page.evaluate(() => run("stop"));
    await page.evaluate(() => release("resume"));
    await page.waitForFunction(() => calls.filter(({ name }) => name === "stop").length === 2);
    assert.equal(await page.evaluate(() => hook.latestJob.status), "stopping");
    assert.deepEqual(await page.evaluate(() => calls.filter(({ name }) => name === "stop").map(({ arguments: args }) => args[2])), ["job", "job"]);
  } finally { await close(); }
});

test("an internal draft save updates its baseline even when subsequent apply fails", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(async () => { failNext.apply = { code: "point_configuration_uncertain", status: 503 }; await run("prepare", [crop, points, 1]); });
    assert.equal(await page.evaluate(() => savedDrafts.length), 1);
    assert.equal(await page.evaluate(() => savedDrafts[0].draft.revision), 2);
    assert.equal(await page.evaluate(() => savedDrafts[0].draft.points[0].name), "Portão");
    assert.equal(await page.evaluate(() => appliedArtifacts.length), 0);
    assert.equal(await page.evaluate(() => hook.catalog.draft.revision), 2);
    assert.equal(await page.evaluate(() => calls.some(({ name }) => name === "create")), false);
  } finally { await close(); }
});


test("recovery button resumes with no selected points, leaving the pending queue untouched", async () => {
  const { page, close } = await fixture();
  try {
    await page.evaluate(() => {
      server.revision += 1;
      server.jobs = [{ id: "recovery", revision: 1, status: "recovery_required", created_at: 10, updated_at: 20, can_resume: true, can_stop: false }];
      hook.refresh();
    });
    await page.waitForFunction(() => hook.latestJob?.can_resume);
    await page.evaluate(() => run("resume"));
    assert.deepEqual(await page.evaluate(() => calls.find((call) => call.name === "resume").arguments.slice(3)), ["resume", 1, []]);
  } finally { await close(); }
});
