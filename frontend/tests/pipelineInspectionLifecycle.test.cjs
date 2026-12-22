const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const ts = require('typescript');
const React = require('react');

const nodes = tree => !tree || typeof tree !== 'object' ? [] : Array.isArray(tree) ? tree.flatMap(nodes) : [tree, ...nodes(tree.props?.children)];
const snapshot = session => ({session, sequence: 0, nodes: [], deliveries: [], dropped: 0});

function harness({ publication = false, imageProps } = {}) {
  const decoded = [], revoked = [];
  const state = [], effects = [], timers = new Map(), requests = [], closed = [], observers = new Set();
  let cursor = 0, dirty = true, tree, nextTimer = 0;
  const schedule = (callback, delay, interval = false) => { timers.set(++nextTimer, {callback, delay, interval}); return nextTimer; };
  const hooks = {...React,
    useCallback(callback) { return callback; },
    useState(initial) {
      const index = cursor++;
      if (!(index in state)) state[index] = typeof initial === 'function' ? initial() : initial;
      return [state[index], value => {
        const next = typeof value === 'function' ? value(state[index]) : value;
        if (!Object.is(next, state[index])) { state[index] = next; dirty = true; }
      }];
    },
    useRef(initial) { const index = cursor++; return state[index] ||= {current: initial}; },
    useEffect(callback, dependencies) {
      const index = cursor++, previous = effects[index];
      if (!previous || dependencies.some((value, i) => !Object.is(value, previous.dependencies[i]))) {
        effects[index] = {dependencies, callback, cleanup: previous?.cleanup, pending: true};
      }
    },
  };
  const request = (kind, value, options) => new Promise((resolve, reject) => requests.push({kind, value, signal: options?.signal, resolve, reject}));
  const api = {
    openPipelineInspection: (value, options) => request('open', value, options),
    getPipelineInspection: (value, options) => request('get', value, options),
    closePipelineInspection: async session => { closed.push(session); },
  };
  const context = {exports: {}, AbortController, DOMException, Blob,
    fetch: (url, options) => request('image', url, options),
    URL: {createObjectURL: () => 'blob:' + decoded.length, revokeObjectURL: url => revoked.push(url)},
    Image: class {
      naturalWidth = 320; naturalHeight = 240;
      decode() { return new Promise((resolve, reject) => decoded.push({resolve, reject})); }
    },
    setTimeout: (fn, ms) => schedule(fn, ms), clearTimeout: id => timers.delete(id),
    window: {setTimeout: (fn, ms) => schedule(fn, ms), clearTimeout: id => timers.delete(id), setInterval: (fn, ms) => schedule(fn, ms, true), clearInterval: id => timers.delete(id)},
    IntersectionObserver: class {
      constructor(callback) { this.callback = callback; }
      observe() { observers.add(this); }
      disconnect() { observers.delete(this); }
    },
    require(name) {
      if (name === 'react') return hooks;
      if (name === 'react-dom') return {createPortal: children => children};
      if (name === 'react/jsx-runtime') return require(name);
      if (name.endsWith('/api')) return api;
      if (name.endsWith('/i18n')) return {i18n: {useI18n: () => ({t: key => key})}};
      if (name === '@toposync/plugin-api') return {fetchToposync: context.fetch, resolveToposyncUrl: value => value};
      if (name.endsWith('/Icon')) return {Icon: 'icon'};
      if (name === './inspectionRead') return readContext.exports;
      if (name === './pairedInspection') return {readInspectionResponse: async () => new Uint8Array([1])};
      if (name === './InspectionStageImage') return {InspectionStageImage: 'stage-image'};
      if (name === './PairedInspectionVideo') return {PairedInspectionVideo: 'paired-video'};
      if (['./inspectionSources', './inspectionSharing', './pairedInspection'].includes(name)) return {};
      if (name.endsWith('.css')) return {};
      throw Error(name);
    },
  };
  const compile = filename => ts.transpileModule(fs.readFileSync(path.join(__dirname, '../src/ui/streams', filename), 'utf8'), {
    compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX},
  }).outputText;
  const readContext = {...context, exports: {}};
  vm.runInNewContext(compile('inspectionRead.ts'), readContext);
  if (!imageProps) vm.runInNewContext(compile('PipelineInspectionPanel.tsx') + '\nexports.Flow = InspectionFlow;', context);
  if (imageProps) vm.runInNewContext(compile('InspectionStageImage.tsx'), context);
  const props = imageProps || {pipeline: {name: 'demo', graph: {nodes: publication ? [{id: 'publish', operator: 'stream.publish_video'}] : []}},
    onRemove() {}, reportExecutions() {}};
  function render() {
    let iterations = 0;
    while (dirty) {
      assert.ok(++iterations <= 25, 'effects must settle without a render loop');
      dirty = false; cursor = 0; tree = imageProps ? context.exports.InspectionStageImage(props) : context.exports.Flow(props);
      for (const node of nodes(tree)) if (node.ref && typeof node.ref === 'object') node.ref.current ||= {};
      for (const effect of effects) if (effect?.pending) { effect.pending = false; effect.cleanup?.(); effect.cleanup = effect.callback(); }
    }
    return tree;
  }
  const find = predicate => nodes(render()).find(predicate);
  const flush = async () => { await new Promise(setImmediate); render(); };
  const fire = delay => {
    for (const [id, timer] of [...timers]) if (timer.delay === delay) {
      if (!timer.interval) timers.delete(id);
      timer.callback();
    }
    render();
  };
  render();
  return {requests, closed, timers, flush, fire, find, decoded, revoked,
    update: values => { Object.assign(props, values); dirty = true; render(); },
    visible: value => { for (const observer of observers) observer.callback([{isIntersecting: value}]); render(); },
    loading: () => !!find(n => n.props?.role === 'status'),
    error: () => !!find(n => n.props?.role === 'alert'),
    unmount: () => { for (const effect of effects) effect?.cleanup?.(); assert.equal(observers.size, 0); },
  };
}

test('an initially offscreen flow never opens a session or starts a clock', async () => {
  const h = harness(); await h.flush();
  h.visible(false); await h.flush();
  assert.equal(h.requests.length, 0); assert.equal(h.timers.size, 0);
  h.visible(true); await h.flush(); assert.equal(h.requests.length, 1);
  h.requests[0].resolve(snapshot('visible')); await h.flush();
  h.visible(false); await h.flush();
  assert.deepEqual(h.closed, ['visible']); assert.equal(h.timers.size, 0);
  h.unmount();
});

test('snapshot reads are sequential and an error does not start a retry loop', async () => {
  const h = harness(); h.visible(true); await h.flush();
  h.fire(400); h.fire(400); assert.equal(h.requests.length, 1);
  h.requests[0].resolve(snapshot('session')); await h.flush();
  h.fire(400); await h.flush(); h.fire(400); assert.equal(h.requests.length, 2);
  h.requests[1].reject(Error('denied')); await h.flush();
  h.fire(400); assert.equal(h.requests.length, 2); assert.equal(h.error(), true);
  assert.deepEqual(h.closed, ['session']); h.unmount(); assert.equal(h.timers.size, 0);
});

test('unmount during a snapshot aborts it and releases the session only once', async () => {
  const h = harness(); h.visible(true); await h.flush();
  h.requests[0].resolve(snapshot('session')); await h.flush(); h.fire(400); await h.flush();
  h.unmount(); assert.equal(h.requests[1].signal.aborted, true);
  h.requests[1].resolve(snapshot('session')); await h.flush();
  assert.deepEqual(h.closed, ['session']); h.fire(400); assert.equal(h.requests.length, 2); assert.equal(h.timers.size, 0);
});

test('repeated visibility changes cancel pending reads and release late sessions', async () => {
  const h = harness(); h.visible(true); await h.flush();
  for (let i = 0; i < 50; i++) {
    const pending = h.requests.at(-1);
    h.visible(false); assert.equal(pending.signal.aborted, true);
    pending.resolve(snapshot('late-' + i)); await h.flush();
    assert.equal(h.timers.size, 0);
    h.visible(true); await h.flush(); assert.ok(h.timers.size <= 2);
  }
  assert.equal(h.requests.length, 51); assert.equal(h.closed.length, 50);
  h.unmount(); h.requests.at(-1).reject(Error('aborted')); await h.flush(); assert.equal(h.timers.size, 0);
});

test('a stalled opening times out without automatic retry or late resurrection', async () => {
  const h = harness(); h.visible(true); await h.flush();
  const pending = h.requests[0]; h.fire(2500);
  assert.equal(pending.signal.aborted, true);
  pending.reject(new DOMException('Aborted', 'AbortError')); await h.flush();
  assert.equal(h.error(), true); h.fire(400); assert.equal(h.requests.length, 1);
  h.unmount(); assert.equal(h.timers.size, 0);
});

test('published flows hand over reads to paired video without a second snapshot loop', async () => {
  const h = harness({publication: true}); h.visible(true); await h.flush();
  h.requests[0].resolve(snapshot('published')); await h.flush();
  h.fire(400); h.fire(400); await h.flush(); assert.equal(h.requests.length, 1);
  h.visible(false); assert.deepEqual(h.closed, ['published']);
  h.unmount(); assert.equal(h.timers.size, 0);
});

const imageNode = (sequence, label) => ({
  node_id: 'detector', operator: 'vision.detect', state: 'analyzed', image_sequence: sequence,
  image_available: true, expires_at: Date.now() / 1000 + 1,
  detections: [{box:[0.1, 0.2, 0.5, 0.7], label, score:0.9}], visuals: [],
});
const imageProperties = () => ({
  session:'session A', node:imageNode(7, 'vehicle'), revision:'revision A', now:Date.now(), boxes:true,
  onAccessLost: () => assert.fail('unexpected loss of access'),
});

test('changing sequences during decode preserves image and label as a unit', async () => {
  const h = harness({imageProps:imageProperties()});
  await h.flush();
  assert.match(h.requests[0].value, /session%20A\/images\/detector\/7$/);
  h.requests[0].resolve({ok:true, status:200}); await h.flush();
  h.update({node:imageNode(8, 'person')});
  assert.equal(h.find(n => n.type === 'img'), undefined);
  h.decoded[0].resolve(); await h.flush();
  assert.equal(h.find(n => n.type === 'li').props.children[0], 'vehicle');
  const first = h.find(n => n.type === 'img').props.src;
  h.requests[1].resolve({ok:true,status:200}); await h.flush();
  assert.equal(h.find(n => n.type === 'img').props.src, first);
  h.decoded[1].resolve(); await h.flush();
  assert.equal(h.find(n => n.type === 'li').props.children[0], 'person');
  assert.deepEqual(h.revoked, [first]);
  h.unmount(); assert.equal(h.revoked.length, 2);
});

test('expired images and encoder contention have distinct states and bounded retries', async () => {
  const h = harness({imageProps:imageProperties()}); await h.flush();
  const has = key => !!h.find(n => n.props?.children === key);
  assert(has('inspection.waiting_image'));
  h.requests[0].resolve({ok:false,status:429}); await h.flush();
  assert(has('inspection.waiting_image'));
  h.fire(200); await h.flush();
  h.requests[1].resolve({ok:false,status:410}); await h.flush();
  assert(has('inspection.frame_expired'));
  h.fire(200); await h.flush(); assert.equal(h.requests.length, 2);
  h.update({node:imageNode(9, 'person')}); await h.flush();
  h.requests[2].resolve({ok:true,status:200}); await h.flush();
  h.decoded[0].reject(Error('decode')); await h.flush();
  assert(has('inspection.image_failed')); h.unmount();
});

test('offscreen cleanup discards late decode and authorization failure stops image reads', async () => {
  let denied = 0;
  const props = {...imageProperties(), onAccessLost: () => denied++};
  const h = harness({imageProps:props}); await h.flush();
  h.requests[0].resolve({ok:false,status:403}); await h.flush();
  h.fire(200); await h.flush();
  assert.equal(denied, 1); assert.equal(h.requests.length, 1); h.unmount();
  const reopened = harness({imageProps:imageProperties()}); await reopened.flush();
  reopened.requests[0].resolve({ok:true,status:200}); await reopened.flush();
  reopened.unmount(); reopened.decoded[0].resolve(); await reopened.flush();
  assert.equal(reopened.revoked.length, 1);
  assert.equal(reopened.find(n => n.type === 'img'), undefined);
});
