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
let recognition, latest, sourceData;
const { CameraSourcePanoramaSection } = load("CameraSourcePanoramaSection.tsx", {
  react: React,
  "@toposync/plugin-api": { resolveToposyncUrl: (value) => value },
  "../api/camerasApi": { CameraPanoramaRequestError: class extends Error {} },
  "./PanoramaCropEditor": { PanoramaImage: () => null },
  "./panoramaCrop": { FULL_PANORAMA_CROP: crop, panoramaPreviewCrop: () => crop, validPanoramaCrop: () => false, samePanoramaCrop: () => true },
  "./useCameraSourcePanorama": {
    isPanoramaJobRunning: (job) => ["preparing", "capturing", "processing", "stopping"].includes(job?.status),
    useCameraSourcePanorama: () => ({ data: sourceData ?? { job: { id: "capture", status: "partial", phase: "complete", physical_state: "stopped",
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
