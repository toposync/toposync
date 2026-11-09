const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const typescript = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

const modules = {};
for (const file of ["navigationPoints.ts", "PanoramaPointList.tsx", "CameraNavigationPointsPanel.tsx", "sourcePanoramaTranslations.ts"]) {
  const source = typescript.transpileModule(fs.readFileSync(path.join(__dirname, "../src/settings", file), "utf8"), {
    compilerOptions: { module: typescript.ModuleKind.CommonJS, target: typescript.ScriptTarget.ES2022, jsx: typescript.JsxEmit.React, esModuleInterop: true },
  }).outputText;
  const module = { exports: {} };
  new Function("module", "exports", "require", source)(module, module.exports, (name) => modules[name] ?? require(name));
  modules[`./${file.replace(/\.tsx?$/, "")}`] = module.exports;
}
const { CameraNavigationPointProgress, CameraNavigationPointsPanel } = modules["./CameraNavigationPointsPanel"];
const translations = modules["./sourcePanoramaTranslations"].sourcePanoramaTranslations;

test("a resumed preparation remains visible after it ends instead of showing an older success", () => {
  const { latestNavigationPointJob } = modules["./navigationPoints"];
  const previousSuccess = { id: "previous-success", created_at: 20, updated_at: 30, status: "completed" };
  const resumed = { id: "resumed", created_at: 10, resumed_at: 40, updated_at: 50, status: "running" };
  assert.equal(latestNavigationPointJob([previousSuccess, resumed]).id, "resumed");
  for (const status of ["partial", "interrupted", "recovery_required", "completed"]) {
    assert.equal(latestNavigationPointJob([previousSuccess, { ...resumed, status }]).id, "resumed", status);
  }
  assert.equal(latestNavigationPointJob([{ ...previousSuccess, status: "running" }, { ...resumed, status: "partial" }]).id, "previous-success");
});

function render(status, reason, locale = "pt-BR", jobOverrides = {}) {
  const messages = translations[locale];
  const text = (key, values = {}) => (messages[`ext.cameras.source_panorama.${key}`] ?? key)
    .replace(/{{(\w+)}}/g, (_, name) => values[name] ?? name);
  return renderToStaticMarkup(React.createElement(CameraNavigationPointProgress, {
    job: { artifact_id: "active", artifact_revision: 1, status, phase: "failed", physical_state: "stopped", current_point_id: "current", created_at: 10, updated_at: 20,
      counts: { ready: 1 }, items: [], error: "point_original_return_unconfirmed", recovery: { error: reason }, can_resume: true, ...jobOverrides },
    catalog: { artifact_id: "active", artifact_revision: 1, points: [{ id: "current", name: "Portão" }] }, text, diagnostic: (code) => text(`diagnostic_${code}`), locale, onResume: () => {},
  }));
}

test("recovery names the physical point and explains the specific failure in both locales", () => {
  for (const locale of ["pt-BR", "en"]) {
    for (const reason of ["visual_error_increased", "visual_response_inconsistent"]) {
      const html = render("recovery_required", reason, locale);
      assert.ok(html.includes("Portão"));
      assert.ok(html.includes(translations[locale][`ext.cameras.source_panorama.diagnostic_${reason}`]));
      assert.match(html, /role="status"/);
    }
  }
});

test("unlocated presets retain their names and specific recognition reasons in results", () => {
  for (const locale of ["pt-BR", "en"]) {
    const text = key => translations[locale][`ext.cameras.source_panorama.${key}`] ?? key;
    const reason = locale === "en" ? "More than one place matches this image." : "Mais de um lugar corresponde a esta imagem.";
    const html = renderToStaticMarkup(React.createElement(CameraNavigationPointProgress, {
      job: { status: "partial", phase: "complete", physical_state: "stopped", created_at: 10, updated_at: 20,
        counts: { ready: 0, unlocated: 1 }, items: [{ point_id: "existing", status: "unlocated",
          error: "panorama_visual_localization_ambiguous" }] },
      catalog: { points: [{ id: "existing", name: "Janela" }] },
      text, diagnostic: code => {
        assert.equal(code, "panorama_visual_localization_ambiguous");
        return reason;
      }, locale,
    }));
    assert.ok(html.includes(`Janela: ${text("point_unlocated")}`));
    assert.ok(html.includes(reason));
    assert.ok(!html.includes("point_unlocated") && !html.includes("panorama_visual_localization_ambiguous"));
  }
});

test("current point and verified count are announced without the elapsed clock", () => {
  for (const locale of ["pt-BR", "en"]) {
    const html = render("running", null, locale);
    assert.match(html, /<p role="status">[^<]*Portão<\/p>/);
    const announcements = [...html.matchAll(/<[^>]+role="status"[^>]*>(.*?)<\//g)].map(match => match[1]);
    assert.ok(!announcements.some(text => text.includes(locale === "en" ? "Time in this run:" : "Tempo nesta execução:")));
  }
});

test("elapsed time excludes the interrupted interval and freezes when the resumed run ends", (context) => {
  context.mock.method(Date, "now", () => 105_000);
  for (const locale of ["pt-BR", "en"]) {
    const label = translations[locale]["ext.cameras.source_panorama.points_job_elapsed"];
    assert.ok(render("running", null, locale, { resumed_at: 100 }).includes(label.replace("{{time}}", "0:05")));
    assert.ok(render("interrupted", null, locale, { resumed_at: 100, updated_at: 103 }).includes(label.replace("{{time}}", "0:03")));
    assert.ok(render("completed", null, locale).includes(label.replace("{{time}}", "0:10")));
    assert.ok(render("running", null, locale, { resumed_at: 106 }).includes(label.replace("{{time}}", "0:00")));
  }
});

test("completed recovery hides old diagnostics and identical errors appear only once", () => {
  const message = translations["pt-BR"]["ext.cameras.source_panorama.diagnostic_visual_error_increased"];
  assert.ok(!render("completed", "visual_error_increased").includes(message));
  const common = translations["pt-BR"]["ext.cameras.source_panorama.diagnostic_point_original_return_unconfirmed"];
  assert.equal(render("recovery_required", "point_original_return_unconfirmed").split(common).length - 1, 1);
});

test("finished jobs label their physical observation as historical while active recovery stays current", () => {
  for (const locale of ["pt-BR", "en"]) {
    const historical = locale === "en" ? "State when this preparation ended: Camera stop confirmed" : "Estado ao encerrar esta preparação: Parada da câmera confirmada";
    for (const status of ["completed", "partial", "interrupted", "failed"]) {
      assert.ok(render(status, null, locale).includes(historical), `${locale}: ${status}`);
    }
    for (const status of ["running", "stopping", "recovery_required"]) {
      assert.ok(!render(status, null, locale).includes(historical), `${locale}: ${status}`);
    }
  }
});

test("pending recovery keeps inventory and resume available but disables a new recognition", () => {
  const renderPanel = (status) => renderToStaticMarkup(React.createElement(CameraNavigationPointsPanel, {
    catalog: { capabilities: {}, inventory: { status: "current" }, points: [{ id: "point", status: "unlocated", resource_present: true, source_supported: true }] },
    job: { status, phase: "failed", physical_state: "stopped", created_at: 10, updated_at: 20, counts: { ready: 0 }, items: [], can_resume: true, recovery: { state: "returning" } },
    text: (key) => key, diagnostic: (key) => key, locale: "pt-BR", onResume: () => {}, onStop: () => {},
  }));
  const recovering = renderPanel("recovery_required");
  assert.match(recovering, /<button[^>]*disabled=""[^>]*>points_recognize<\/button>/);
  assert.match(recovering, /<button type="button" class="chipButton">points_job_recover_only<\/button>/);
  assert.match(recovering, /<button class="chipButton" type="button">points_inventory_refresh<\/button>/);
  assert.doesNotMatch(renderPanel("partial"), /<button[^>]*disabled=""[^>]*>points_recognize<\/button>/);
});

test("preparation from another panorama is identified and cannot resume its points from this image", () => {
  for (const locale of ["pt-BR", "en"]) {
    const text = key => translations[locale][`ext.cameras.source_panorama.${key}`] ?? key;
    for (const context of [{ artifact_id: "candidate", artifact_revision: 1 }, { artifact_id: "active", artifact_revision: 2 }]) {
      for (const status of ["partial", "recovery_required", "running"]) {
        const html = renderToStaticMarkup(React.createElement(CameraNavigationPointProgress, {
          job: { ...context, status, phase: "locating", physical_state: "stopped", created_at: 10, updated_at: 20,
            counts: { ready: 1 }, items: [], can_resume: true, recovery: { state: "returning" } },
          catalog: { artifact_id: "active", artifact_revision: 1, points: [] }, text, diagnostic: code => code,
          locale, onResume: () => {}, onStop: () => {},
        }));
        assert.ok(html.includes(text("points_job_other_panorama")), `${locale}: ${status}`);
        assert.ok(!html.includes(`>${text("points_job_resume")}</button>`));
        assert.equal(html.includes(`>${text("points_job_recover_only")}</button>`), status === "recovery_required");
        assert.equal(html.includes(`>${text("points_job_stop")}</button>`), status === "running");
      }
    }
    const matching = render("partial", null, locale, { artifact_id: "active", artifact_revision: 1 });
    assert.ok(matching.includes(`>${text("points_job_resume")}</button>`));
    assert.ok(!matching.includes(text("points_job_other_panorama")));
  }
});

test("failure before saving the initial view offers stop verification instead of a return", () => {
  for (const locale of ["pt-BR", "en"]) {
    const text = key => translations[locale][`ext.cameras.source_panorama.${key}`] ?? key;
    const html = renderToStaticMarkup(React.createElement(CameraNavigationPointProgress, {
      job: { status: "recovery_required", phase: "failed", physical_state: "stop_unconfirmed",
        created_at: 10, updated_at: 20, counts: { ready: 0 }, items: [], can_resume: true,
        recovery: null, error: "camera_discovery_failed" },
      catalog: null, text, diagnostic: code => text(`diagnostic_${code}`), locale, onResume: () => {},
    }));
    assert.ok(html.includes(locale === "en" ? "Verify camera stop" : "Verificar parada da câmera"));
    assert.ok(html.includes(text("diagnostic_camera_discovery_failed")));
    assert.ok(!html.includes(text("points_job_recover_only")));
    assert.ok(!html.includes(text("points_job_recover_only_hint")));
    assert.match(html, /<button type="button" class="chipButton">/);
  }
});

test("editor merge conflicts show guidance while existing translated reasons remain intact", () => {
  const { PanoramaPointList } = modules["./PanoramaPointList"];
  for (const locale of ["pt-BR", "en"]) {
    const messages = translations[locale];
    const text = (key) => messages[`ext.cameras.source_panorama.${key}`] ?? key;
    const guidance = text("diagnostic_point_revision_conflict");
    for (const reason of ["point_revision_conflict", guidance]) {
      const html = renderToStaticMarkup(React.createElement(PanoramaPointList, {
        points: [{ id: "conflict", name: "Portão", status: "needs_revalidation", reason,
          persistence: "preset", u: .5, v: .5 }], selectedId: "conflict", editable: false,
        persistenceOptions: ["preset"], text, eligible: () => true,
      }));
      assert.ok(html.includes(guidance), `${locale}: ${reason}`);
      assert.ok(!html.includes("point_revision_conflict"));
    }
  }
});
