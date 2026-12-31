const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const vm = require('node:vm');

const context = { exports: {}, URL, crypto: { randomUUID: () => 'id' } };
vm.runInNewContext(ts.transpileModule(
  fs.readFileSync(path.join(__dirname, '../src/parsing.ts'), 'utf8'),
  { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } },
).outputText, context);
const { parseCameras, serializeCameras } = context.exports;

test('camera settings preserve explicit exclusive PTZ control confirmation', () => {
  const parsed = parseCameras({ devices: [{
    id: 'camera', name: 'Camera', enabled: true,
    control: { type: 'onvif', automation_exclusive_control_confirmed: true },
    onvif: { xaddr: 'http://camera' }, sources: [], metadata: {},
  }] });
  assert.equal(parsed[0].control.automation_exclusive_control_confirmed, true);
  const serialized = serializeCameras(parsed);
  assert.equal(serialized.devices[0].control.automation_exclusive_control_confirmed, true);
});

test('camera settings never carry exclusive confirmation into non-PTZ control', () => {
  const serialized = serializeCameras([{
    id: 'camera', name: 'Camera', enabled: true,
    control: { type: 'none', automation_exclusive_control_confirmed: true },
    onvif: null, sources: [], metadata: {},
  }]);
  assert.equal(serialized.devices[0].control.automation_exclusive_control_confirmed, false);
});

test('source display removes credentials and query without accepting unsafe schemes', () => {
  assert.equal(context.exports.sourceAddressForDisplay('rtsp://user:secret@relay:8554/path?token=private#secret'), 'rtsp://relay:8554/path');
  assert.equal(context.exports.sourceAddressForDisplay('not a URL'), '');
  assert.equal(context.exports.sourceAddressForDisplay('javascript:alert(1)'), '');
});

test("a data source survives editing and adding a video without becoming a stream", () => {
  const sources = [{ id: "events", name: "Observations", kind: "data", role: "custom", origin: { type: "data" },
    view_id: "porch", ingest: { mode: "direct" }, enabled: true }];
  const parsed = parseCameras({ devices: [{ id: "front", name: "Front", sources }] });
  let saved = serializeCameras(parsed).devices[0];
  assert.equal(saved.sources[0].kind, "data");
  assert.equal(saved.sources[0].origin.type, "data");
  assert.equal(saved.sources[0].origin.rtsp_url, "");
  assert.equal(saved.sources[0].is_default, false);
  assert.equal(saved.sources[0].ingest.mode, "direct");
  parsed[0].sources.push(context.exports.createDefaultCameraSource(1, { id: "main" }));
  saved = serializeCameras(parsed).devices[0];
  assert.equal(saved.sources[0].is_default, false);
  assert.equal(saved.sources[0].view_id, "porch");
  assert.equal(saved.sources[1].is_default, true);
});
