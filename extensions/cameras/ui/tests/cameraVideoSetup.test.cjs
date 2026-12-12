const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");

const compiled = ts.transpileModule(fs.readFileSync(path.join(__dirname, "../src/settings/cameraVideoSetup.ts"), "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;

const local = { mode: "centralized", host_server_id: "local" };
const source = { id: "main", kind: "video", enabled: true, ingest: local };
const camera = { id: "cam", enabled: true, sources: [source] };
const direct = { ...source, ingest: { mode: "direct", host_server_id: "local" } };
const view = { id: "live", owner_kind: "camera_source", camera_id: "cam",
  variants: [{ id: "variant", camera_source_id: "main", enabled: true }] };
const publication = { owner_kind: "camera_source", camera_id: "cam", camera_source_id: "main", enabled: true };
const signal = new AbortController().signal;

function setup(overrides = {}) {
  const calls = [];
  const api = {
    async fetchStreamPublications() { return [publication]; },
    async fetchCameraLiveViews() { return [view]; },
    async fetchVideoEngineStatus() { return { running: false }; },
    async reconcileStreamPublications() { calls.push("reconcile"); },
    async updateCameraSourcePublication() { calls.push("publish"); },
    async startVideoEngine() { calls.push("start"); },
    ...overrides,
  };
  const exports = {};
  new Function("exports", "require", compiled)(exports, name => {
    assert.equal(name, "../api/camerasApi");
    return api;
  });
  return { calls, ...exports };
}

test("a draft never publishes, a slow save reconciles the whole batch once even across remounts", async () => {
  let release;
  let writes = 0;
  const { reconcileSavedVideos, savedVideoMatches } = setup({
    reconcileStreamPublications() {
      writes++;
      return new Promise(resolve => { release = resolve; });
    },
  });
  const saved = { devices: [camera, { ...camera, id: "other" }] };
  assert.equal(savedVideoMatches(camera, source, undefined), false);
  assert.equal(savedVideoMatches(camera, source, { ...camera, sources: [] }), false);
  assert.equal(savedVideoMatches(camera, source, { ...camera, sources: [direct] }), false);
  assert.equal(savedVideoMatches(camera, source, camera), true);
  await reconcileSavedVideos(saved, 0, null, saved.devices);
  assert.equal(writes, 0);
  const first = reconcileSavedVideos(saved, 1, [], saved.devices);
  const second = reconcileSavedVideos(saved, 1, null, saved.devices);
  assert.equal(first, second);
  assert.equal(writes, 1);
  release();
  await first;
  await reconcileSavedVideos(saved, 2, saved.devices, saved.devices);
  assert.equal(writes, 1);
});

test("direct intake skips publishing and shared service even if the user had previously started a local test", async () => {
  const { prepareVideo, reconcileSavedVideos, calls } = setup({
    fetchStreamPublications() { throw Error("must not reach streaming in direct mode"); },
  });
  await reconcileSavedVideos({}, 1, [], [{ ...camera, sources: [direct] }]);
  assert.equal((await prepareVideo(camera.id, direct, "start", signal)).stage, "direct");
  assert.deepEqual(calls, []);
});

test("a remote host is preserved without ever starting the local service", async () => {
  const { prepareVideo, calls } = setup({ fetchVideoEngineStatus() { throw Error("unexpected local engine"); } });
  const remote = { ...source, ingest: { mode: "centralized", host_server_id: "upstairs" } };
  assert.equal((await prepareVideo(camera.id, remote, "start", signal)).liveViewId, view.id);
  assert.deepEqual(calls, []);
});

test("another camera, a pipeline or a disabled source cannot stand in for the saved video", async () => {
  const others = [{ ...view, camera_id: "other" }, { ...view, owner_kind: "pipeline_output" },
    { ...view, enabled: false }, { ...view, variants: [{ id: "v", camera_source_id: "other" }] },
    { ...view, variants: [{ id: "v", camera_source_id: "main", enabled: false }] }];
  const { prepareVideo, calls } = setup({ async fetchCameraLiveViews() { return others; } });
  assert.equal((await prepareVideo(camera.id, source, "check", signal)).stage, "missing");
  assert.deepEqual(calls, []);
});

test("after a lost reconcile response verify the publication before offering another attempt", async () => {
  let available = false;
  let writes = 0;
  const { prepareVideo } = setup({
    async fetchCameraLiveViews() { return available ? [view] : []; },
    async reconcileStreamPublications() { writes++; available = true; throw Error("lost response"); },
  });
  for (let i = 0; i < 2; i++) {
    assert.equal((await prepareVideo(camera.id, source, "retry", signal)).stage, "enable");
  }
  assert.equal(writes, 1);
});

test("preserve explicit off until consent, one PUT reconciles even when its response is lost", async () => {
  let enabled = false;
  let writes = 0;
  const { prepareVideo, calls } = setup({
    async fetchStreamPublications() { return [{ ...publication, enabled }]; },
    async fetchCameraLiveViews() { return enabled ? [view] : []; },
    async updateCameraSourcePublication(cameraId, sourceId, patch) {
      assert.deepEqual([cameraId, sourceId, patch], ["cam", "main", { enabled: true }]);
      writes++;
      enabled = true;
      throw Error("lost response");
    },
  });
  for (const action of ["check", "retry", "start"]) {
    assert.equal((await prepareVideo(camera.id, source, action, signal)).stage, "disabled");
  }
  assert.equal(writes, 0);
  assert.equal((await prepareVideo(camera.id, source, "publish", signal)).stage, "enable");
  assert.equal(writes, 1);
  assert.deepEqual(calls, []);
});

test("engine start requires opt-in, re-reads actual state on error and never restarts a running service", async () => {
  let running = false;
  let starts = 0;
  const { prepareVideo } = setup({
    async fetchVideoEngineStatus() { return { running }; },
    async startVideoEngine() { starts++; running = true; throw Error("lost response"); },
  });
  assert.equal((await prepareVideo(camera.id, source, "check", signal)).stage, "enable");
  assert.equal(starts, 0);
  assert.equal((await prepareVideo(camera.id, source, "start", signal)).stage, "connecting");
  assert.equal((await prepareVideo(camera.id, source, "start", signal)).liveViewId, "live");
  assert.equal(starts, 1);
});

test("a failed start distinguishes port conflict from permission issues without rendering backend errors", async () => {
  for (const [status, expected] of [[409, "port"], [403, "permission"]]) {
    let reads = 0;
    const { prepareVideo, videoFailure } = setup({
      async fetchVideoEngineStatus() { reads++; return { running: false }; },
      async startVideoEngine() { throw Object.assign(Error("private detail"), { status }); },
    });
    await assert.rejects(prepareVideo(camera.id, source, "start", signal), e => videoFailure(e) === expected);
    assert.equal(reads, 2);
  }
});

test("only advancing presented frames from this camera and source qualify and expire after five seconds", () => {
  const monitor = setup().presentedVideo("cam", "main");
  const present = (time, overrides = {}) => monitor.accept({
    epoch: "a", cameraId: "cam", sourceId: "main", width: 1280, height: 720, sequence: time,
    presentedAt: time, mediaTime: time / 1000, ...overrides,
  }, time);
  present(0);
  present(20, { mediaTime: 0 });
  assert.equal(monitor.recent(30), false);
  present(40);
  assert.equal(monitor.recent(45), true);
  assert.equal(monitor.recent(5040), false);
  present(5100);
  assert.equal(monitor.recent(5100), false);
  present(5140);
  assert.equal(monitor.recent(5140), true);
  present(5180, { cameraId: "another" });
  assert.equal(monitor.recent(5180), false);
  present(5200);
  present(5300, { sourceId: "sub" });
  assert.equal(monitor.recent(5300), false);
  present(5400);
  present(5450, { epoch: "b" });
  assert.equal(monitor.recent(5450), false);
  monitor.accept(null, 5500);
  assert.equal(monitor.recent(5500), false);
});

test("addresses must be valid and diagnostics never print their credentials or query", () => {
  const { videoAddressValid, safeVideoAddress } = setup();
  assert.equal(videoAddressValid("rtsp://host:8554/stream"), true);
  assert.equal(videoAddressValid("rtsps://host/stream"), true);
  for (const value of ["rtsp://", "", "https://host", "rtsp://bad port:99999"]) assert.equal(videoAddressValid(value), false);
  assert.equal(safeVideoAddress("rtsp://name:password@host:8554/path?secret=1"), "rtsp://host:8554");
  assert.equal(safeVideoAddress("not an address"), "");
});
