const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const vm = require('node:vm');

function loadApi(fetch) {
  const context = { exports: {}, fetch, AbortSignal, URLSearchParams, require: name => {
    if (name === '@toposync/plugin-api') return {
      fetchToposync: (url, init) => fetch(`/ingress${url}`, init),
      parseHttpError: require('../../../../frontend/packages/plugin-api/basePath').parseHttpError,
    };
    if (name === '../parsing') return { readRecord: value => value };
    throw new Error(name);
  } };
  vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.join(__dirname, '../src/api/camerasApi.ts'), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText, context);
  return context.exports;
}

test('current source preserves decoder evidence and cancellation without changing physical default', async () => {
  const calls = [];
  const api = loadApi(async (url, options) => {
    calls.push({ url, options });
    return new Response('frame', { headers: {
      'X-Toposync-Snapshot-Freshness': 'decoder',
      'X-Toposync-Snapshot-Capture-Evidence': 'unverified',
      'X-Toposync-Snapshot-Frame-Age-Seconds': '0.3',
    } });
  });
  const controller = new AbortController();
  const result = await api.fetchCameraSnapshotDetails('relay camera', 'main', controller.signal, true, 'decoder');
  assert.equal(result.headers.get('X-Toposync-Snapshot-Capture-Evidence'), 'unverified');
  assert.equal(result.headers.get('X-Toposync-Snapshot-Freshness'), 'decoder');
  assert.equal(await result.blob.text(), 'frame');
  assert.equal(calls[0].url, '/ingress/api/cameras/cameras/relay%20camera/snapshot?source_id=main&fresh=true&freshness=decoder');
  assert.equal(calls[0].options.signal, controller.signal);
  const blob = await api.fetchCameraSnapshot('relay camera', 'main', undefined, true);
  assert.equal(await blob.text(), 'frame');
  assert.equal(calls[1].url, '/ingress/api/cameras/cameras/relay%20camera/snapshot?source_id=main&fresh=true');
});

test('unverified physical capture keeps the existing error instead of retrying weaker freshness', async () => {
  let calls = 0;
  const api = loadApi(async () => {
    calls++;
    return new Response(JSON.stringify({ detail: 'Physical capture unavailable' }), {
      status: 503, headers: { 'X-Toposync-Snapshot-Freshness': 'unverifiable' },
    });
  });
  await assert.rejects(api.fetchCameraSnapshot('camera', 'main', undefined, true), error => {
    assert.equal(api.isCameraSnapshotFreshnessUnverifiableError(error), true);
    return true;
  });
  assert.equal(calls, 1);
});
