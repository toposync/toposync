const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const typescript = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

function load(file, dependencies) {
  const source = typescript.transpileModule(fs.readFileSync(path.join(__dirname, "../src/settings", file), "utf8"), {
    compilerOptions: { module: typescript.ModuleKind.CommonJS, target: typescript.ScriptTarget.ES2022, jsx: typescript.JsxEmit.React, esModuleInterop: true },
  }).outputText;
  const module = { exports: {} };
  new Function("module", "exports", "require", source)(module, module.exports, (name) => {
    if (!(name in dependencies)) throw new Error(`Unexpected dependency: ${name}`);
    return dependencies[name];
  });
  return module.exports;
}

const navigationPoints = load("navigationPoints.ts", {});
const crop = { u_start: 0, u_width: 1, v_start: 0, v_height: 1 };
let recognition, latest, sourceData, plan;
const { CameraSourcePanoramaSection } = load("CameraSourcePanoramaSection.tsx", {
  react: React,
  "@toposync/plugin-api": { resolveToposyncUrl: (value) => value },
  "../api/camerasApi": { CameraPanoramaRequestError: class extends Error {} },
  "./PanoramaCropEditor": { PanoramaImage: () => null },
  "./panoramaCrop": { FULL_PANORAMA_CROP: crop, panoramaPreviewCrop: () => crop, validPanoramaCrop: () => false, samePanoramaCrop: () => true },
  "./useCameraSourcePanorama": {
    isPanoramaJobRunning: (job) => ["preparing", "capturing", "processing", "stopping"].includes(job?.status),
    useCameraSourcePanorama: () => ({ plan, data: sourceData ?? { job: { id: "capture", status: "partial", phase: "complete", physical_state: "stopped",
      captures_accepted: 19, preset_recognition: { job_id: recognition.id, progress: recognition } } } }),
  },
  "./cameraSourcePanoramaStyles": {},
  "./CameraPanoramaTelemetry": { CameraPanoramaTelemetry: () => null },
  "./CameraNavigationPointsPanel": {
    CameraNavigationPointsPanel: () => null,
    CameraNavigationPointProgress: ({ job }) => React.createElement("span", { "data-recognition-job-id": job.id }),
  },
  "./useCameraNavigationPoints": { useCameraNavigationPoints: () => ({ latestJob: latest }) },
  "./navigationPoints": navigationPoints,
  "../elements/panoramaCoverage": {},
});

const { sourcePanoramaTranslations } = load("sourcePanoramaTranslations.ts", {});
function guidance(options, proposedPlan, locale = "pt-BR") {
  latest = null;
  sourceData = { preparation_version: 1, capture_modes: { single_frame: true, scan: true }, ...options };
  plan = proposedPlan;
  const t = (key, parameters, fallback) => sourcePanoramaTranslations[locale][key] ?? fallback ?? key;
  try {
    return renderToStaticMarkup(React.createElement(CameraSourcePanoramaSection, {
      cameraId: "camera", sourceId: "main", enabled: true, persisted: true, ui: {},
      i18n: { useI18n: () => ({ locale, t }) },
    }));
  } finally {
    sourceData = undefined;
    plan = undefined;
  }
}

test("first capture explains motion before asking for confirmation and keeps extra movements off", () => {
  const guided = guidance({}, { decision: "confirm", unknown_fields: ["patrol"] });
  assert.match(guided, /rastreamento de pessoas, a patrulha e o retorno automático/);
  assert.match(guided, /Confirmar e gerar/);
  assert.doesNotMatch(guided, /type="checkbox"/);
  const legacy = guidance({ preparation_version: undefined });
  assert.match(legacy, /type="checkbox"/);
  assert.doesNotMatch(legacy, /checked=""/);
  assert.match(guidance({}, { decision: "scan" }, "en"), /Turn off automatic camera movement/);
});

test("blocked camera control takes precedence over a previous scan decision", () => {
  for (const reason of ["motion_automation_unqualified", "external_automation_active"]) {
    const markup = guidance({}, { decision: "scan", reason });
    assert.doesNotMatch(markup, /panorama-generate/);
    assert.match(markup, /panorama-photo/);
    assert.match(markup, /Verificar novamente/);
    assert.match(markup, reason === "external_automation_active" ? /pode se mover sozinha/ : /confirmar quem controla/);
  }
});

test("an interrupted scan needs a confirmed stop before offering more movement, even with an older scan decision", () => {
  for (const preparation_version of [1, undefined]) {
    for (const physical_state of ["unknown", "stop_unconfirmed", "ownership_lost"]) {
      const job = { id: "capture", operation: "capture", status: "interrupted", physical_state,
        captures_accepted: 1, can_resume: true, can_return: true };
      const markup = guidance({ preparation_version, job }, { decision: "scan" });
      assert.match(markup, /Verificar novamente/);
      assert.match(markup, /Usar imagem atual/);
      assert.doesNotMatch(markup, /Gerar panorâmica|Retomar captura|Voltar ao enquadramento inicial|type="checkbox"/);
    }
  }
});

test("fixed references explain framing and the distinction between a crop and the notification area", () => {
  const fixed = { capture_modes: { single_frame: true, scan: false } };
  const photo = { decision: "photo", reason: "movement_not_available" };
  const markup = guidance(fixed, photo);
  assert.match(markup, /Usar imagem atual/);
  assert.match(markup, /ângulo ou o zoom/);
  assert.doesNotMatch(markup, /panorama-generate|Parar captura|rastreamento de pessoas/);
  const saved = guidance({ ...fixed, active: { id: "frame", created_at: 1, projection: "image_plane" } }, photo);
  assert.match(saved, /Atualizar imagem atual/);
  assert.match(saved, /área de aviso é definida na planta/);
  assert.doesNotMatch(saved, /Gerar uma nova panorâmica/);
});

test("a direct still explains the video limitation without a movement warning", () => {
  const active = { id: "frame", created_at: 1, projection: "image_plane" };
  const job = { id: "job", operation: "capture", result_kind: "photo", artifact_id: "frame",
    status: "partial", physical_state: "not_applicable", movement_attempted: false,
    captures_accepted: 1, fallback_reason: "stream_unavailable" };
  const markup = guidance({ active, job }, { decision: "scan" });
  assert.match(markup, /O vídeo estava indisponível. Salvamos uma foto sem mover a câmera/);
  assert.doesNotMatch(markup, /confirmar a parada|Parar captura|Parada confirmada/);
});

test("motion guidance separates unexpected tracking, stop requested, stop confirmed and loss of control", () => {
  const capture = { id: "job", operation: "capture", result_kind: "none", captures_accepted: 2, movement_attempted: true };
  const render = (status, physical_state, extra) => guidance({ job: { ...capture, status, physical_state, ...extra } });
  const moving = render("capturing", "unknown");
  assert.match(moving, /A câmera seguiu alguém/);
  assert.match(moving, /Parar captura e conferir/);
  assert.match(moving, /Sair desta tela mantém a captura/);
  assert.doesNotMatch(moving, /pode se mover sozinha/);
  assert.match(render("stopping", "unknown"), /Pedimos para parar/);
  assert.match(render("interrupted", "stopped"), /Parada confirmada/);
  for (const state of ["unknown", "stop_unconfirmed"]) {
    const interrupted = render("interrupted", state);
    assert.match(interrupted, /Não conseguimos confirmar a parada/);
    assert.doesNotMatch(interrupted, /Parada confirmada/);
  }
  const lost = render("capturing", "ownership_lost");
  assert.match(lost, /perdeu o controle/);
  assert.doesNotMatch(lost, /Parar captura e conferir/);
  assert.match(render("failed", "unknown", { fallback_reason: "external_automation_active" }), /pode se mover sozinha/);
  assert.doesNotMatch(render("processing", "stopped"), /A câmera seguiu alguém|Parar captura e conferir/);
});

for (const [status, time, latestTime, visible] of [
  ["partial", 10, 20, false], ["partial", 10, null, true], ["partial", 30, 20, true],
  ["running", 10, 20, true], ["recovery_required", 10, 20, true],
]) {
  test(`recognition ${status} at ${time}, latest preparation at ${latestTime}: visible=${visible}`, () => {
    recognition = { id: "recognition", status, created_at: time, updated_at: time };
    latest = latestTime === null ? null : { id: "preparation", status: "completed", created_at: latestTime, updated_at: latestTime };
    const markup = renderToStaticMarkup(React.createElement(CameraSourcePanoramaSection, {
      cameraId: "camera", sourceId: "main", enabled: true, persisted: true, ui: {},
      i18n: { useI18n: () => ({ locale: "pt-BR", t: (key) => key }) },
    }));
    assert.equal(markup.includes('data-recognition-job-id="recognition"'), visible);
  });
}

test("an existing panorama does not hide an unconfirmed return behind collapsed details", () => {
  latest = null;
  sourceData = {
    active: { id: "previous", created_at: 1, image_url: "/previous.jpg", quality: { status: "ready", reasons: [] } },
    job: { id: "capture", status: "partial", phase: "complete", physical_state: "stopped", captures_accepted: 20,
      can_return: true, can_resume: false, outcomes: { acquisition: "incomplete", reconstruction: "ready", return: "unverified" } },
  };
  try {
    const markup = renderToStaticMarkup(React.createElement(CameraSourcePanoramaSection, {
      cameraId: "camera", sourceId: "main", enabled: true, persisted: true, ui: {},
      i18n: { useI18n: () => ({ locale: "pt-BR", t: (key) => key }) },
    }));
    const beforeDetails = markup.split("<details")[0];
    assert.ok(beforeDetails.includes('data-testid="panorama-independent-outcomes"'));
    assert.ok(beforeDetails.includes("ext.cameras.source_panorama.outcome_unverified"));
    assert.ok(beforeDetails.includes("ext.cameras.source_panorama.return_camera"));
  } finally {
    sourceData = undefined;
  }
});

for (const phase of ["recognizing_presets", "stopping_recognition"]) {
  test(`${phase} keeps partial acquisition visible without claiming capture is still running`, () => {
    latest = null;
    sourceData = { job: {
      id: "capture", status: "preparing", phase, physical_state: "moving", captures_accepted: 22,
      recognize_presets: true, operation: "capture",
      outcomes: { acquisition: "incomplete", reconstruction: "ready", return: "verified" },
    } };
    try {
      const markup = renderToStaticMarkup(React.createElement(CameraSourcePanoramaSection, {
        cameraId: "camera", sourceId: "main", enabled: true, persisted: true, ui: {},
        i18n: { useI18n: () => ({ locale: "pt-BR", t: (key) => key }) },
      }));
      const milestones = [...markup.matchAll(/<li([^>]*)>([\s\S]*?)<\/li>/g)];
      const capture = milestones.find((item) => item[2].includes("milestone_capture"));
      const assembly = milestones.find((item) => item[2].includes("milestone_assemble"));
      assert.ok(capture && !capture[1].includes('data-complete="true"'));
      assert.ok(assembly && assembly[1].includes('data-complete="true"'));
      assert.ok(markup.includes("ext.cameras.source_panorama.recognition_background"));
      assert.ok(!markup.includes("ext.cameras.source_panorama.capture_background"));
    } finally { sourceData = undefined; }
  });
}
