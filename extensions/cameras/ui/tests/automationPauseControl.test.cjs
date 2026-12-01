const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const source = fs.readFileSync(path.join(__dirname, '../src/live/AutomationPauseControl.tsx'), 'utf8');
const code = ts.transpileModule(source, { compilerOptions: {
  module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.React, esModuleInterop: true,
} }).outputText;
function render(overrides = {}, pending = '', error = '') {
  const state = { mode: 'active', revision: 1, resume_at: null, server_time: 1000,
    configured: true, maintenance_paused: false, blocked_reason: '', manual_moving: false, can_control: true, ...overrides };
  const values = [state, pending, error, 1000];
  const exports = {};
  const react = { ...React, useState: () => [values.shift(), () => {}], useRef: value => ({current:value}), useEffect: () => {} };
  vm.runInNewContext(code, { exports, require: name => name === 'react' ? react : { resolveToposyncUrl: value => value }, Date });
  return renderToStaticMarkup(exports.AutomationPauseControl({cameraId:'front', i18n:{useI18n:() => ({t:key => key.split('.').pop()})}}));
}
test('pause states expose one primary action and preserve the countdown', () => {
  assert.match(render(), />\s*pause<\/button>/);
  const timed = render({mode:'timed', resume_at:1102});
  assert.match(timed, /timed 1:42/);
  assert.match(timed, />\s*resume<\/button>/);
  assert.match(timed, />hold<\/button>/);
  const held = render({mode:'held'});
  assert.match(held, /held/);
  assert.doesNotMatch(held, />hold<\/button>/);
});
test('manual motion, maintenance and missing permission cannot expose unsafe resume', () => {
  for (const state of [{mode:'manual'}, {manual_moving:true}, {maintenance_paused:true},
    {blocked_reason:'stop_unconfirmed'}, {can_control:false}, {configured:false}]) {
    assert.doesNotMatch(render(state), />\s*resume<\/button>|>\s*pause<\/button>/);
  }
  assert.match(render({mode:'held'}, 'resume'), /resuming/);
  assert.match(render({mode:'held'}, '', 'network'), /unavailable/);
  assert.match(render({mode:'held'}, '', 'network'), /disabled=""/);
});
