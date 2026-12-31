const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const vm = require("node:vm");

function load(name, dependencies = {}) {
  const source = fs.readFileSync(path.resolve(__dirname, "../src/settings", name + ".ts"), "utf8");
  const result = ts.transpileModule(source, { compilerOptions: {
    target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS,
  } });
  const context = { URL, exports: {}, require: name => dependencies[name] || {} };
  vm.runInNewContext(result.outputText, context);
  return context.exports;
}
const { cameraPage, cameraChecklist, primaryVideo } = load("cameraChecklist", {
  "./cameraVideoSetup": load("cameraVideoSetup"),
  "./useCameraSourcePanorama": load("useCameraSourcePanorama"),
});
const camera = { id: "one", name: "Entrada", control: { type: "none" }, enabled: true,
  sources: ["low", "main", "off"].map(id => ({
    id, enabled: id !== "off", is_default: id === "main", kind: "video", role: id,
    origin: { type: "rtsp", rtsp_url: "rtsp://local.test/" + id },
  })),
};
const reference = { camera_id: camera.id, source_id: "main" };
const active = { ...reference, quality: { status: "ready", reasons: [] }, projection: "image_plane" };
const contexts = { camera_id: camera.id, compositions: [] };
const state = (options = {}) => cameraChecklist(pt => pt, {
  camera, persisted: true, contexts, pipelines: [], panorama: { ...reference, active }, ...options,
});
const space = (mapping, id = "house") => ({ id, camera_elements: [
  { has_mapping: mapping === "active", mapping: { mapping } },
] });

test("camera links keep explicit sections and legacy returns without running setup", () => {
  assert.equal(cameraPage(new URLSearchParams("camera_id=c&guided=1&source_id=s")), "panorama");
  assert.equal(cameraPage(new URLSearchParams("camera_id=c&source_id=s&section=mapping")), "mapping");
  assert.equal(cameraPage(new URLSearchParams("section=unknown&camera_id=c&source_id=s")), "overview");
  assert.equal(cameraPage(new URLSearchParams("section=add")), "add");
  assert.equal(cameraPage(new URLSearchParams()), "overview");
  assert.equal(primaryVideo(camera).id, "main");
  assert.equal(primaryVideo(camera, "low").id, "low");
  assert.equal(primaryVideo(camera, "off").id, "main");
});

test("missing and stale responses cannot masquerade as an empty library or a valid map", () => {
  const pending = state({ contexts: { ...contexts, camera_id: "old" }, pipelines: null, panorama: null });
  for (const key of ["panorama", "mapping", "pipelines"]) assert.equal(pending.badges[key].label, "Verificando…");
  for (const value of [{ ...active, stale: true }, { ...active, source_id: "low" },
      { ...active, quality: { status: "ready", reasons: ["check"] } }]) {
    const result = state({ panorama: { ...reference, active: value } });
    assert.equal(result.next, "panorama");
    assert.equal(result.badges.mapping.label, "Falta imagem");
  }
  const error = state({ contextError: true });
  assert.equal(error.badges.mapping.tone, "error");
  assert.equal(error.badges.pipelines.label, "Criar primeiro fluxo");
});

test("a valid photo, draft, active map and partial coverage remain separate", () => {
  assert.equal(state().badges.panorama.label, "Foto de referência");
  assert.equal(state().badges.mapping.label, "Posicionar no espaço");
  for (const [mapping, label] of [["absent","Calibrar"],["draft","Retomar calibração"],["review_required","Revisar mapa"]]) {
    const result = state({ contexts: { ...contexts, compositions: [space(mapping)] } });
    assert.equal(result.badges.mapping.label, label);
    assert.equal(result.next, "mapping");
  }
  const mapped = state({ contexts: { ...contexts, compositions: [space("active"), space("active"), space("draft","other")] } });
  assert.equal(mapped.badges.mapping.label, "1 espaço mapeado");
  assert.equal(mapped.next, "pipelines");
  const partial = state({ panorama: { ...reference, active: { ...active, projection: "sphere", status: "partial" } } });
  assert.equal(partial.badges.panorama.label, "Cobertura parcial");
  assert.equal(partial.next, "mapping");
});

test("the checklist prioritizes motion alerts and access failures over optional setup", () => {
  assert.equal(state({ sourceStatus: "unauthorized" }).next, "general");
  assert.equal(state({ testStage: "access" }).next, "general");
  assert.equal(state({ testStage: "stale" }).next, "sources");
  assert.equal(state({ publicationError: true }).next, "sources");
  assert.equal(state({ persisted: false }).badges.general.label, "Rascunho");
  for (const physical_state of ["ownership_lost", "stop_unconfirmed"]) {
    const result = state({ panorama: { ...reference, job: { physical_state } }, sourceStatus: "unauthorized" });
    assert.equal(result.next, "panorama");
    assert.equal(result.badges.panorama.tone, "error");
  }
});

test("an internal producer or an enabled flow is not evidence of observed execution", () => {
  const label = flows => state({ pipelines: flows }).badges.pipelines.label;
  assert.equal(label([{ implicit: true, enabled: true }]), "Criar primeiro fluxo");
  assert.equal(label([{ enabled: false }]), "Revisar e ativar");
  assert.equal(label([{ enabled: true }]), "1 ativado");
  const observed = { enabled: true, execution: { state: "observed" } };
  assert.equal(label([observed]), "1 em execução");
  assert.equal(label([observed, { enabled: true, activation_blocked: true }]), "Revisar fluxos");
  assert.equal(label([{ ...observed, execution: { state: "interrupted" } }]), "Revisar fluxos");
});

test("an enabled integration source supports flows without asking for video capture", () => {
  const metadata = { ...camera, sources: [{ id: "data", kind: "data", enabled: true, origin: { type: "data" } }] };
  assert.equal(primaryVideo(metadata), undefined);
  const result = state({ camera: metadata, panorama: null });
  assert.equal(result.badges.sources.label, "Dados da integração");
  assert.equal(result.next, "pipelines");
});
