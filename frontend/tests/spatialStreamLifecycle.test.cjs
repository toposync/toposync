const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const ts = require('typescript');
const vm = require('node:vm');

test('spatial streams release hidden demand, ignore late startup, and resume until destroyed', async () => {
  const listeners = new Set(), intervals = new Map(), timeouts = new Map();
  const requests = [], heartbeats = [];
  let timer = 0, releasePrime, playbackStarts = 0, closed = 0;
  const document = {
    hidden: true,
    addEventListener: (name, listener) => { assert.equal(name, 'visibilitychange'); listeners.add(listener); },
    removeEventListener: (name, listener) => { assert.equal(name, 'visibilitychange'); listeners.delete(listener); },
  };
  const visibility = hidden => { document.hidden = hidden; for (const listener of listeners) listener(); };
  const flush = () => new Promise(setImmediate);
  const api = {
    async fetchLiveViewPlayback(...args) {
      requests.push(args);
      return { live_view: { id: 'view' }, variant: { id: 'sub', role: 'sub' }, camera_id: 'camera',
        camera_source_id: 'lens', transmission: { id: 'transmission' }, urls: { outputs: [{ protocol: 'mse', output_id: 'sub', url: '/video' }] } };
    },
    primeTransmissionDemand: () => releasePrime ? Promise.resolve() : new Promise(resolve => { releasePrime = resolve; }),
    async heartbeatTransmissionDemand(value) { heartbeats.push(value); },
  };
  const context = {
    exports: {}, document, AbortController, DOMException,
    crypto: { randomUUID: () => 'session' },
    URL: { revokeObjectURL() {} },
    window: {
      setInterval: callback => { intervals.set(++timer, callback); return timer; },
      clearInterval: id => intervals.delete(id),
      setTimeout: callback => { timeouts.set(++timer, callback); return timer; },
      clearTimeout: id => timeouts.delete(id),
    },
    require(name) {
      if (name === '@toposync/plugin-api') return require('../packages/plugin-api');
      if (name === './api') return api;
      if (name === './projection') return { sanitizeMediaContentRect: value => value };
      if (['hls.js', '@cycjimmy/jsmpeg-player', 'three'].includes(name)) return {};
      throw new Error(`Unexpected dependency: ${name}`);
    },
  };
  const source = fs.readFileSync(path.join(__dirname, '../../extensions/spatial_video/ui/src/streamTexture.ts'), 'utf8');
  vm.runInNewContext(ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText, context);
  const stream = new context.exports.StreamTextureSource({ id: 'projection', liveViewId: 'view', variantId: 'sub',
    cameraId: 'camera', cameraSourceId: 'lens', role: 'sub', transmissionId: 'transmission' });
  stream.startMse = async function () {
    playbackStarts++;
    this.mseSocket = { close() { closed++; } };
    this.video = { pause() {}, removeAttribute() {}, load() {} };
    this.texture = { dispose() {} };
    this.setSnapshot({ status: 'playing', texture: this.texture });
  };

  stream.start();
  assert.equal(requests.length, 0, 'initially hidden must not acquire a source');
  assert.equal(listeners.size, 1);
  visibility(false);
  await flush();
  assert.equal(requests.length, 1);
  visibility(true);
  assert.equal(requests[0][2].aborted, true);
  releasePrime();
  await flush();
  assert.equal(playbackStarts, 0, 'late priming must not revive a hidden stream');
  assert.equal(intervals.size, 0);

  visibility(false);
  await flush();
  stream.start();
  assert.equal(requests.length, 2, 'repeated start must not duplicate acquisition');
  assert.equal(playbackStarts, 1);
  assert.equal(intervals.size, 1);
  visibility(true);
  assert.equal(heartbeats[0].signal.aborted, true, 'in-flight demand belongs to the playback lifetime');
  assert.equal(closed, 1);
  assert.equal(intervals.size, 0);
  assert.equal(stream.getSnapshot().texture, null);

  visibility(false);
  await flush();
  assert.equal(playbackStarts, 2);
  stream.destroy();
  assert.equal(closed, 2);
  assert.equal(listeners.size, 0);
  assert.equal(intervals.size, 0);
  visibility(true); visibility(false); stream.start();
  assert.equal(requests.length, 3, 'destroyed streams must stay closed');

  const stale = new context.exports.StreamTextureSource({
    liveViewId: 'view', variantId: 'sub', cameraId: 'camera', cameraSourceId: 'other',
    role: 'sub', transmissionId: 'transmission',
  });
  let demand = 0;
  api.primeTransmissionDemand = async () => { demand++; };
  stale.start();
  await flush();
  assert.equal(stale.getSnapshot().status, 'error');
  assert.match(stale.getSnapshot().message, /fonte/);
  assert.equal(demand, 0);
  stale.destroy();
  assert.equal(listeners.size, 0);

  const aborted = new AbortController();
  aborted.abort();
  await assert.rejects(stream.waitForVideoFrame({}, aborted.signal), { name: 'AbortError' });
  assert.equal(timeouts.size, 0, 'late play completion must not install an orphan frame timer');
});

function spatialModule(name) {
  const body = fs.readFileSync(path.join(__dirname, '../../extensions/spatial_video/ui/src', name + '.ts'), 'utf8');
  const context = { exports: {}, require: value => spatialModule(value.replace(/^\.\//, '')) };
  vm.runInNewContext(ts.transpileModule(body, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText, context);
  return context.exports;
}

test('each spatial variant uses only its own references, including clipping and interpolation', () => {
  const { resolveProjectionCandidates } = spatialModule('candidates');
  const { resolveActiveProjectionPose } = spatialModule('ptzProjection');
  const view = (source, pan, offset, role = 'main') => ({
    id: source + pan, pose_reference: { pan, tilt: 0 },
    stream_scope: { compatible_source_ids: [source], compatible_roles: [role] },
    projection_model: {
      image_region: { top_left: { x: 0, y: 0 }, bottom_right: { x: 1, y: 1 } },
      world_quad: {
        top_left: { x: offset, z: 0 }, top_right: { x: offset + 2, z: 0 },
        bottom_left: { x: offset, z: 2 }, bottom_right: { x: offset + 2, z: 2 },
      },
    },
  });
  const area = { id: 'clip', type: 'area', props: { vertices: [{ x: 0, z: 0 }, { x: 3, z: 0 }, { x: 0, z: 3 }] } };
  const a = view('a', 0, 0, 'sub'), b = view('b', 0.4, 12), other = view('b', 0.8, 14);
  const variant = (id, role) => ({ id: 'variant-' + id, camera_source_id: id, role, enabled: true });
  const va = variant('a', 'sub'), vb = variant('b', 'main');
  function choose(sets, variants, prefer = () => false) {
    const element = { id: 'element', props: {
      calibrated_views: sets, camera_id: 'cam', spatial_video: { clip_area_element_id: 'clip' },
    } };
    return resolveProjectionCandidates([element, area], { area: { layerGroup: 'areas' } },
      [{ id: 'publication', camera_id: 'cam', variants }], prefer)[0];
  }
  const first = choose([a, b], [vb, va]);
  assert.equal(first.cameraSourceId, 'a');
  assert.deepEqual(Array.from(first.controlPointSets, set => set.id), [a.id]);
  const preferred = candidate => candidate.cameraSourceId === 'b';
  for (const sets of [[a, b, other], [other, b, a]]) {
    const selected = choose(sets, [va, vb], preferred);
    assert.equal(selected.cameraSourceId, 'b');
    assert.notEqual(selected.id, first.id);
    assert.equal(selected.id, choose(sets, [vb]).id);
    assert.equal(choose(sets, [vb, va]).id, first.id);
    assert.ok(selected.areaClipWarning);
    assert.ok(selected.controlPointSets.every(set => set.stream_scope.compatible_source_ids[0] === 'b'));
    const pose = resolveActiveProjectionPose({
      sets: selected.controlPointSets, fallback: selected.initialControlPointSet, ptzStatus: { pan: 0.6, tilt: 0 },
    });
    assert.equal(pose.status, 'interpolated');
    assert.ok(pose.set.control_points.every(point => point.world.x >= 12));
  }
  assert.equal(choose([a], [vb]), undefined);
  assert.equal(choose([a], [{ ...va, role: 'main' }]), undefined);
  assert.equal(choose([a], [{ ...va, enabled: false }]), undefined);
  assert.notEqual(first.id, choose([a], [{ ...va, id: 'replacement' }]).id);
});
