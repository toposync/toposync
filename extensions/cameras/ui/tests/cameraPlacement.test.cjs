const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");

const compiled = ts.transpileModule(fs.readFileSync(path.join(__dirname, "../src/tools/addCameraTool.ts"), "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;

function fixture(fetchCamerasIndex) {
  const context = {
    exports: {}, AbortController,
    require(name) {
      if (name === "../api/camerasApi") return { fetchCamerasIndex };
      if (name === "../constants") return { ADD_CAMERA_TOOL_ID: "add", CAMERA_ELEMENT_TYPE_ID: "camera", CAMERAS_EXTENSION_ID: "cameras" };
      throw new Error(name);
    },
  };
  vm.runInNewContext(compiled, context);
  const { cameraPlacementTranslations, createAddCameraTool } = context.exports;
  const tool = createAddCameraTool({
    t: (key, args) => cameraPlacementTranslations["pt-BR"][key].replace("{{camera}}", args?.camera ?? ""),
  });
  const created = [], opened = [], unavailable = [];
  const session = resourceId => tool.createSession({
    resourceId,
    createElement(type, element) { created.push({ type, element }); return "instance"; },
    openEditor(id) { opened.push(id); },
    onResourceUnavailable() { unavailable.push(resourceId); },
  });
  return { tool, created, opened, unavailable, session };
}

const source = { id: "primary", kind: "video", enabled: true, role: "main" };
const camera = { id: "entry", name: "Portão", enabled: true, sources: [source] };
const click = { kind: "down", button: 0, world: { x: 2, z: 3 } };
const settle = () => new Promise(resolve => setImmediate(resolve));

test("empty and disabled lists lead to separate settings actions without creating a camera", async () => {
  let cameras = [];
  const { tool, created, session } = fixture(async () => ({ cameras }));
  const empty = await tool.prepare();
  assert.equal(empty.resources.length, 0);
  assert.equal(empty.settings.label, "Adicionar câmera");
  assert.equal(empty.settings.params.section, "add");
  for (const item of [{ ...camera, enabled: false }, { ...camera, sources: [{ ...source, enabled: false }] },
    { ...camera, sources: [{ ...source, kind: "audio" }] }]) {
    cameras = [item];
    const disabled = await tool.prepare();
    assert.equal(disabled.resources.length, 0);
    assert.equal(disabled.settings.label, "Configurar câmera");
    assert.equal(disabled.settings.params.section, "general");
    assert.equal(disabled.settings.params.camera_id, camera.id);
  }
  session(undefined).onPointerEvent(click);
  await settle();
  assert.equal(created.length, 0);
});

test("a camera is placed once at the gesture, with the confirmed id and current default video source", async () => {
  let cameras = [{ ...camera, id: "other" }, camera];
  const { tool, created, opened, session } = fixture(async () => ({ cameras }));
  const ready = await tool.prepare();
  assert.deepEqual(Array.from(ready.resources, entry => entry.id), ["other", "entry"]);
  assert.match(ready.resources[1].hint, /Portão/);
  const placement = session(ready.resources[1].id);
  placement.onPointerEvent({ ...click, kind: "move" });
  placement.onPointerEvent({ ...click, button: 1 });
  assert.equal(created.length, 0);
  cameras = [{ ...camera, name: "Garagem", sources: [source, { ...source, id: "other-video", is_default: true }] }];
  placement.onPointerEvent(click);
  placement.onPointerEvent(click);
  await settle();
  assert.equal(created.length, 1);
  const { element, type } = created[0];
  assert.equal(type, "camera");
  assert.deepEqual({ ...element.position }, { x: 2, y: 0, z: 3 });
  assert.deepEqual({ ...element.props }, { camera_id: "entry", source_id: "other-video", camera_name: "Garagem", view_mode: "ceiling" });
  assert.deepEqual(opened, ["instance"]);
});

test("a removed or inaccessible camera returns to selection and never silently picks a different camera", async () => {
  for (const read of [async () => ({ cameras: [{ ...camera, id: "other" }] }), async () => { throw new Error("denied"); }]) {
    const { session, unavailable, created, opened } = fixture(read);
    session("entry").onPointerEvent(click);
    await settle();
    assert.deepEqual(unavailable, ["entry"]);
    assert.deepEqual(created, []);
    assert.deepEqual(opened, []);
  }
});

test("a delayed revalidation cannot insert an element after switching tools", async () => {
  let signal, finish;
  const { session, created, unavailable } = fixture(requestSignal => {
    signal = requestSignal;
    return new Promise(resolve => { finish = resolve; });
  });
  const placement = session("entry");
  placement.onPointerEvent(click);
  placement.dispose();
  assert.equal(signal.aborted, true);
  finish({ cameras: [camera] });
  await settle();
  assert.deepEqual(created, []);
  assert.deepEqual(unavailable, []);
});
