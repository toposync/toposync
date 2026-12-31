const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const ts = require("typescript");
const THREE = require("three");
const { renderToStaticMarkup } = require("react-dom/server");

const source = fs.readFileSync(path.resolve(__dirname, "../src/ui/notifications/pipelinesNotifications.tsx"), "utf8");
const compiled = ts.transpileModule(source, { compilerOptions: {
  target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true,
} }).outputText;
const trail = {};
const trailSource = fs.readFileSync(path.resolve(__dirname, "../src/ui/notifications/screenTrail.ts"), "utf8");
new Function("exports", "require", ts.transpileModule(trailSource, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText)(trail, require);
const rendererModule = { exports: {} };
const unexpectedActivity = () => assert.fail("Tracking must not invoke the separate activity renderer");
new Function("require", "module", "exports", compiled)(name => {
  if (name === "@toposync/plugin-api") return { resolveToposyncUrl: url => url };
  if (name === "../../util/i18n") return { i18n: { t: key => key } };
  if (name === "./screenTrail") return trail;
  if (name === "./ActivityView") return { ActivitySummary: unexpectedActivity, ActivityView: unexpectedActivity };
  if (name === "./activityOverlay") return { createActivity2DOverlay: unexpectedActivity, createActivity3DOverlay: unexpectedActivity };
  return require(name);
}, rendererModule, rendererModule.exports);
const { builtinNotificationRenderers, renderNotificationSpatialStatus } = rendererModule.exports;
const renderer = builtinNotificationRenderers.find(item => item.type === "pipelines.tracking");
const actions = { openImage() {} };
const notification = payload => ({ id: "fixture", type: "pipelines.tracking", title: "Fixture", payload });
const point = (x, extra = {}) => ({ x, z: 1, composition_id: "yard", ...extra });

test("missing mapping has an explanation and creates no pin in either renderer", () => {
  const record = notification({ trail: [], data: { mapping: { status: "unmapped", reason: "camera_configuration_changed" } } });
  assert.equal(renderer.create2DOverlay({ compositionId: "yard" }, record, actions), null);
  assert.equal(renderer.create3DOverlay({ compositionId: "yard" }, record, actions), null);
  const html = renderToStaticMarkup(renderNotificationSpatialStatus(record));
  assert.match(html, /spatial.unavailable/);
  assert.match(html, /reason.configuration_changed/);
  assert.match(html, /role="status"/);
  assert.match(renderToStaticMarkup(renderNotificationSpatialStatus(notification({ trail: [] }))), /reason.unknown/);
});

test("recovery preserves the pin but does not draw through a mapping gap in 2D or 3D", () => {
  const previous = global.document;
  global.document = { createElement: () => ({ getContext: () => null }) };
  try {
    const record = notification({ spatial_status: { status: "ready", had_mapping_gaps: true },
      trail: [point(0), point(1), point(10, { gap_before: true }), point(11)] });
    const overlay2D = renderer.create2DOverlay({ compositionId: "yard" }, record, actions);
    assert.equal(overlay2D.pin().x, 11);
    assert.deepEqual(overlay2D.pin().trails, [
      [{ x: 0, z: 1 }, { x: 1, z: 1 }],
      [{ x: 10, z: 1 }, { x: 11, z: 1 }],
    ]);
    const overlay3D = renderer.create3DOverlay({ compositionId: "yard", THREE }, record, actions);
    function assertSeparateSegments() {
      assert.equal(overlay3D.object.visible, true);
      const lines = overlay3D.object.children.find(child => child.isLineSegments2);
      assert.ok(lines, "recovery must draw independent line segments");
      const { geometry } = lines;
      assert.equal(geometry.instanceCount, 2);
      const segment = index => ["instanceStart", "instanceEnd"].map(name => {
        const positions = geometry.getAttribute(name);
        return [positions.getX(index), positions.getZ(index)];
      });
      assert.deepEqual(segment(0), [[0, 1], [1, 1]]);
      assert.deepEqual(segment(1), [[10, 1], [11, 1]], "old segment must not be connected to recovery");
    }
    assertSeparateSegments();
    assert.match(renderToStaticMarkup(renderNotificationSpatialStatus(record)), /spatial.partial/);
    const missing = notification({ data: { mapping: { status: "unmapped", reason: "source_point_unavailable" } } });
    overlay3D.update(missing);
    assert.equal(overlay3D.object.visible, false);
    overlay3D.update(record);
    assertSeparateSegments();
    overlay3D.dispose();
    assert.equal(renderer.create2DOverlay({ compositionId: "other" }, record, actions), null);
  } finally {
    global.document = previous;
  }
});

test("a single point has a pin without an invented trail; generic events do not acquire spatial warnings", () => {
  const record = notification({ trail: [point(2)] });
  assert.deepEqual(renderer.create2DOverlay({ compositionId: "yard" }, record, actions).pin().trails, [[{ x: 2, z: 1 }]]);
  assert.equal(renderNotificationSpatialStatus(record), null);
  assert.equal(renderNotificationSpatialStatus({ type: "pipelines.event", payload: {} }), null);
});
