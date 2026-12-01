const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

const source = ts.createSourceFile('StreamsDashboard.tsx', fs.readFileSync(path.join(__dirname,
  '../src/ui/streams/StreamsDashboard.tsx'), 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
let callback;
(function visit(node) {
  if (ts.isPropertyAssignment(node) && node.name.getText(source) === 'onVideoDecode') callback = node.initializer;
  ts.forEachChild(node, visit);
})(source);
const code = ts.transpileModule(`const decode = ${callback.getText(source)};`, {
  compilerOptions: { target: ts.ScriptTarget.ES2022 },
}).outputText;

test('JSMpeg publishes only decoded frames and qualifies geometry against its actual output', () => {
  const frames = [];
  const context = vm.createContext({ cancelled: false, canvas: { width: 960, height: 540 },
    frameEpoch: 'decoder-one', frameSequence: 0,
    frameOutput: { resolution: { width: 960, height: 540 }, content_rect: { x: 0, y: 0, width: 1, height: 1 } },
    frameConsumer: { current: frame => frames.push(frame) }, performance: { now: () => 42 },
    recordWebPlaybackEvent() {}, withTransportTelemetry: x => x, jsmpegOutputId: 'main',
    setFirstFrameReady() {}, resolveOnce() {},
  });
  vm.runInContext(code, context);
  vm.runInContext('decode({currentTime: 1.25}); decode({currentTime: 1.3});', context);
  assert.equal(frames.length, 2);
  assert.equal(frames[1].sequence, 2);
  assert.equal(frames[1].mediaTime, 1.3);
  assert.equal(frames[1].image, context.canvas);
  assert.equal(frames[1].contentRect, context.frameOutput.content_rect);
  context.canvas.width = 640;
  vm.runInContext('decode({currentTime: 1.4});', context);
  assert.equal(frames[2].contentRect, undefined);
  vm.runInContext('decode({currentTime: NaN});', context);
  context.cancelled = true;
  vm.runInContext('decode({currentTime: 2});', context);
  assert.equal(frames.length, 3);
});
