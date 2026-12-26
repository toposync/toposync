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
class CameraPanoramaRequestError extends Error {
  constructor(code) {
    super("Synthetic server diagnostic");
    this.code = code;
  }
}
let recognition, latest, sourceData, plan, actionError;
const { CameraSourcePanoramaSection } = load("CameraSourcePanoramaSection.tsx", {
  react: React,
  "@toposync/plugin-api": { resolveToposyncUrl: (value) => value },
  "../api/camerasApi": { CameraPanoramaRequestError },
  "./MappingRecovery": load("MappingRecovery.tsx", { react: React, "../api/camerasApi": { CameraPanoramaRequestError } }),
  "./PanoramaCropEditor": { PanoramaImage: () => null },
  "./panoramaCrop": { FULL_PANORAMA_CROP: crop, panoramaPreviewCrop: () => crop, validPanoramaCrop: () => false, samePanoramaCrop: () => true },
  "./useCameraSourcePanorama": {
    isPanoramaJobRunning: (job) => ["queued", "preparing", "exploring", "capturing", "returning", "processing", "stopping"].includes(job?.status),
    useCameraSourcePanorama: () => ({ plan, actionError, data: sourceData ?? { job: { id: "capture", status: "partial", phase: "complete", physical_state: "stopped",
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
function guidance(options, proposedPlan, locale = "pt-BR", errorCode) {
  latest = null;
  sourceData = { camera_id: "camera", source_id: "main", preparation_version: 1, capture_modes: { single_frame: true, scan: true }, ...options };
  plan = proposedPlan;
  actionError = errorCode ? new CameraPanoramaRequestError(errorCode) : undefined;
  const t = (key, parameters, fallback) => (sourcePanoramaTranslations[locale][key] ?? fallback ?? key)
    .replace(/{{(\w+)}}/g, (token, name) => parameters?.[name] ?? token);
  try {
    return renderToStaticMarkup(React.createElement(CameraSourcePanoramaSection, {
      cameraId: "camera", sourceId: "main", enabled: true, persisted: true, ui: {}, onContinueMapping: () => {},
      i18n: { useI18n: () => ({ locale, t }) },
    }));
  } finally {
    sourceData = undefined;
    plan = undefined;
    actionError = undefined;
  }
}

test("a missing saved reference has a recovery path distinct from first use and a changed source", () => {
  const missing = { active_reference_reason: "unknown_artifact" };
  const markup = guidance(missing, { decision: "photo", reason: "return_pending" });
  assert.match(markup, /A referência salva desta transmissão não foi encontrada/);
  assert.match(markup, /Restaure os arquivos originais/);
  assert.match(markup, /Atualizar estado/);
  assert.match(markup, /Confira a posição da câmera/);
  assert.doesNotMatch(markup, /panorama-generate|continueMapping|A configuração da transmissão mudou/);
  assert.match(guidance(missing, undefined, "en"), /Restore the original files/);
  assert.doesNotMatch(guidance({ ...missing, preparation_version: undefined }), /Crie uma panorâmica desta cena/);
  assert.doesNotMatch(guidance({}), /Restaure os arquivos originais/);

  const active = { id: "saved", created_at: 1, quality: { status: "ready", reasons: [] } };
  const changed = guidance({ active: { ...active, stale: true, stale_reason: "source_changed" } });
  assert.match(changed, /A configuração da transmissão mudou/);
  assert.doesNotMatch(changed, /Restaure os arquivos originais|continueMapping/);
  const candidate = guidance({ ...missing, candidate: active, candidate_selectable: true });
  assert.match(candidate, /Nova imagem para revisar/);
  assert.match(candidate, /Usar nova imagem/);
  assert.match(candidate, /não recalibra os mapeamentos existentes/);
  assert.doesNotMatch(candidate, /A anterior permanece salva|continueMapping/);
  const restored = guidance({ active });
  assert.match(restored, /continueMapping/);
  assert.doesNotMatch(restored, /Restaure os arquivos originais/);
});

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

test("the same scan and stop states render in either language with localized photo counts", () => {
  const job = { id: "capture", operation: "capture", result_kind: "none", physical_state: "unknown", status: "capturing", captures_accepted: 1 };
  const render = (locale, fields = {}) => guidance({ job: { ...job, ...fields } }, undefined, locale);
  const portuguese = render("pt-BR");
  assert.match(portuguese, /1 fotografia guardada/);
  assert.match(portuguese, /A câmera seguiu alguém/);
  assert.match(portuguese, /Parar captura e conferir/);
  const english = render("en");
  assert.match(english, /1 photograph saved/);
  assert.match(english, /Did the camera follow someone/);
  assert.match(english, /Stop capture and check/);
  assert.doesNotMatch(english, /fotografia|Parar captura|ext\.cameras\.|{{/);
  assert.equal(render("pt-BR"), portuguese);
  assert.match(render("pt-BR", { captures_accepted: 1200 }), /1\.200 fotografias guardadas/);
  assert.match(render("en", { captures_accepted: 1200 }), /1,200 photographs saved/);
  assert.match(render("en", { status: "stopping" }), /Stop requested/);
  assert.match(render("en", { status: "interrupted", physical_state: "stopped" }), /Stop confirmed/);
  assert.match(render("en", { status: "interrupted", physical_state: "stop_unconfirmed" }), /could not confirm that the camera stopped/);
});

test("technical details use singular forms independently for control checks and acquired views", () => {
  const render = (locale, changes) => guidance({ preparation_version: undefined,
    job: { id: "job", status: "capturing", physical_state: "unknown", captures_accepted: 1, ...changes },
  }, undefined, locale);
  const camera = { operation: "verify_control", control_checks_passed: 1 };
  assert.match(render("pt-BR", camera), /1 verificação concluída/);
  assert.match(render("en", camera), /1 check completed/);
  for (const policy_version of [3, 4]) {
    const region = { capture_goal: "initial_region", coverage_progress: { policy_version, qualified_views: 1 } };
    assert.match(render("pt-BR", region), /1 vista /);
    assert.match(render("en", region), /1 (useful )?view /);
    region.coverage_progress.qualified_views = 2;
    assert.match(render("pt-BR", region), /2 vistas/);
    assert.match(render("en", region), /2 (useful )?views/);
  }
});

test("preparation and recovery failures stay localized, with raw server prose only in details", () => {
  const plan = { decision: "photo", reason: "automation_read_failed" };
  for (const [locale, hint, recovery, fallback] of [
    ["pt-BR", /verificar os movimentos automáticos/, /A foto inicial está indisponível/, /Não foi possível confirmar uma etapa/],
    ["en", /check automatic movement/, /The first photo is unavailable/, /A step could not be confirmed/],
  ]) {
    const markup = guidance({}, plan, locale, "initial_unavailable");
    assert.match(markup, hint);
    assert.match(markup, recovery);
    assert.match(markup, /<details><summary>[^<]+<\/summary><p>Synthetic server diagnostic<\/p><\/details>/);
    const unknown = guidance({}, plan, locale, "unrecognized_server_error");
    assert.match(unknown, fallback);
    assert.doesNotMatch(unknown, /ext\.cameras\.|unrecognized_server_error|{{/);
  }
});

test("guided capture keeps the movement warning visible and avoids technical coverage counters", () => {
  const markup = guidance({}, { decision: "confirm", unknown_fields: ["auto_tracking", "automatic_return", "patrol"] });
  assert.match(markup, /<strong>Desligue os movimentos automáticos da câmera\.<\/strong>/);
  assert.match(markup, /Confira no aplicativo da câmera/);
  assert.ok(markup.indexOf("Desligue os movimentos") < markup.indexOf("Confirmar e gerar"));
  const job = { id: "capture", operation: "capture", status: "capturing", physical_state: "unknown",
    result_kind: "none", captures_accepted: 1, capture_goal: "initial_region",
    coverage_progress: { policy_version: 4, qualified_views: 0 } };
  const progress = guidance({ job });
  assert.match(progress, /A câmera seguiu alguém/);
  assert.doesNotMatch(progress, /cobertura bilateral|0 vistas/);
});

test("a stopped scan with an uncertain movement and no return differs from a failed return check", () => {
  const job = { id: "capture", operation: "capture", status: "partial", physical_state: "stopped",
    result_kind: "partial_panorama", movement_attempted: true, captures_accepted: 24,
    issue_codes: ["motion_not_observed"], outcomes: { return: "pending" } };
  assert.match(guidance({ job }), /A câmera parou e pode estar virada para outro lado/);
  assert.match(guidance({ job: { ...job, outcomes: { return: "unverified" } } }), /Não conseguimos confirmar o retorno/);
  assert.doesNotMatch(guidance({ job: { ...job, physical_state: "stop_unconfirmed" } }), /A câmera parou/);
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

test("camera preparation explains profile and inventory blockers even when only a photo is available", () => {
  for (const [reason, message] of [
    ["ptz_profile_required", /selecione o perfil ONVIF/],
    ["preset_inventory_unavailable", /consultar os presets/],
    ["return_pending", /Confira a posição da câmera/],
  ]) {
    const markup = guidance({ capture_modes: { single_frame: true, scan: false } }, { decision: "photo", reason });
    assert.match(markup, message);
    assert.match(markup, /Verificar novamente/);
    assert.match(markup, /panorama-photo/);
    assert.doesNotMatch(markup, /panorama-generate/);
  }
});

test("the guided capture distinguishes the first photo, scan, return and optional photo recovery", () => {
  const capture = { id: "job", operation: "capture", result_kind: "none", captures_accepted: 0 };
  const render = (job) => guidance({ job: { ...capture, ...job } });
  const initial = render({ status: "preparing", phase: "saving_photo", physical_state: "not_applicable" });
  assert.match(initial, /Salvando a imagem atual/);
  assert.doesNotMatch(initial, /Capturando outros ângulos|A câmera seguiu alguém/);
  assert.match(render({ status: "capturing", captures_accepted: 1 }), /Imagem inicial salva. Capturando outros ângulos/);
  assert.match(render({ status: "returning", physical_state: "returning" }), /Voltando ao enquadramento inicial/);
  const interrupted = { status: "interrupted", physical_state: "stopped" };
  assert.doesNotMatch(render(interrupted), /Usar foto salva/);
  assert.match(render({ ...interrupted, can_save_initial: true }), /Usar foto salva/);
});

test("guided panorama keeps incomplete acquisition and unverified return distinct from a ready reconstruction", () => {
  const active = { id: "saved", created_at: 1, projection: "equirectangular", quality: { status: "ready", reasons: [] } };
  const job = { id: "capture", operation: "capture", result_kind: "partial_panorama", status: "ready",
    artifact_id: active.id, movement_attempted: true, physical_state: "stopped", captures_accepted: 8, can_return: true,
    outcomes: { acquisition: "incomplete", reconstruction: "ready", return: "unverified" } };
  const markup = guidance({ active, job }, { decision: "photo", reason: "return_pending" });
  const visible = markup.split("<details")[0];
  assert.match(visible, /Panorâmica parcial/);
  assert.match(visible, /Não conseguimos confirmar o retorno/);
  assert.match(visible, /Voltar ao enquadramento inicial/);
  assert.match(markup, /data-testid="panorama-independent-outcomes"/);
  assert.match(markup, /Incompleta.*Disponível.*Não confirmado/);
  assert.doesNotMatch(markup, /panorama-generate/);
});

test("only the current reference can continue to mapping and a replacement requires an explicit choice", () => {
  const active = { id: "old", created_at: 1, projection: "image_plane" };
  const candidate = { ...active, id: "new", created_at: 2 };
  const nextStep = /ext.cameras.video.continueMapping/;
  assert.match(guidance({ active }), nextStep);
  for (const overrides of [{ camera_id: "other" }, { source_id: "other" }, { active: { ...active, stale: true } }]) {
    assert.doesNotMatch(guidance({ active, ...overrides }), nextStep);
  }
  const choosing = guidance({ active, candidate, candidate_selectable: true });
  assert.match(choosing, /Manter imagem em uso/);
  assert.match(choosing, /Nova imagem/);
  assert.doesNotMatch(choosing, nextStep);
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
