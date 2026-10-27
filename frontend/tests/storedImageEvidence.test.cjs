const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const ts = require('typescript');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const source = fs.readFileSync(path.join(__dirname, '../src/ui/StoredImageEvidence.tsx'), 'utf8');
const compiled = ts.transpileModule(source, { compilerOptions: {
  module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React, esModuleInterop: true,
} }).outputText;
const context = { exports: {}, require: name => name === 'react' ? React
  : name === '@toposync/plugin-api' ? { resolveToposyncUrl: value => value }
  : { i18n: { t: (key, args, fallback) => fallback } } };
vm.runInNewContext(compiled, context);
const polygon = [[20, 20], [40, 20], [40, 40], [20, 40]];
const evidence = { image_size: [100, 100], annotations: [
  { id: 'current', label: 'person', overlay_status: 'matched', polygon },
  { id: 'historical', label: 'car', overlay_status: 'different_capture', polygon },
] };
test('only capture-bound annotations are rendered, with the original image', () => {
  const html = renderToStaticMarkup(React.createElement(context.exports.EvidenceOverlay,
    { evidence, url: '/ingress/test/files/original.webp', label: 'Scene', shown: true }));
  assert.equal((html.match(/<polygon/g) || []).length, 1);
  assert.match(html, /1: person/);
  assert.doesNotMatch(html, /2: car/);
  assert.match(html, /\/ingress\/test\/files\/original.webp/);
});
test('hiding annotations preserves the image and invalid polygons never draw', () => {
  const render = (value, shown) => renderToStaticMarkup(React.createElement(context.exports.EvidenceOverlay,
    { evidence: value, url: '/files/original.webp', label: 'Scene', shown }));
  assert.doesNotMatch(render(evidence, false), /<polygon/);
  assert.match(render(evidence, false), /<image/);
  assert.doesNotMatch(render({ ...evidence, annotations: [{ ...evidence.annotations[0], polygon: [[NaN, 1]] }] }, true), /<polygon/);
});
