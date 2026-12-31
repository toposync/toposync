const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const ts = require('typescript');
const calls = [];
function load(relative, imports = {}) {
  const exports = {};
  const context = { exports, require: name => imports[name], console, URLSearchParams };
  vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.resolve(__dirname, relative), 'utf8'),
    { fileName: relative, compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText, context);
  return exports;
}
const activity = load('../src/util/activity.ts', {
  '@toposync/plugin-api': { resolveToposyncUrl: value => '/test-ingress' + value },
  './api': { requestJson: async (...args) => { calls.push(args); return {}; } },
});
test('activity routes preserve ingress, identifiers and mutation revisions', async () => {
  const signal = new AbortController().signal;
  await activity.getActivity('visit/a', signal);
  await activity.changeActivity('visit/a', 8, 'revoke', signal);
  await activity.changeActivity('visit/a', 9, 'delete', signal);
  assert.equal(calls[0][0], '/test-ingress/api/activity/visit%2Fa');
  assert.equal(calls[1][0], '/test-ingress/api/activity/visit%2Fa/revoke-enrichment');
  assert.equal(calls[1][1].method, 'POST');
  assert.deepEqual(JSON.parse(calls[1][1].body), { expected_revision: 8 });
  assert.equal(calls[2][1].method, 'DELETE');
  assert.ok(calls.every(([, options]) => options.signal === signal && options.cache === 'no-store'));
});
test('only the stable activity identifier can select private history', () => {
  const valid = {type:'occurrences.activity', payload:{occurrence_id:'a'.repeat(64)}};
  assert.equal(activity.activityIdentifier(valid), 'a'.repeat(64));
  for (const value of [null, {}, {occurrence_id:'../../private'}, {occurrence_id:3}]) {
    assert.equal(activity.activityIdentifier({...valid,payload:value}), null);
  }
  assert.equal(activity.activityIdentifier({...valid,type:'other'}), null);
});
test('first in-app notification is scoped to the objective and server activation time before pagination', async () => {
  const signal = new AbortController().signal;
  const cursor = 'b'.repeat(64);
  await activity.listActivityNotices('objective #1', { since: 125.5 }, signal);
  await activity.listActivityNotices('objective #1', { before: cursor }, signal);
  const [first, history] = calls.slice(-2);
  for (const [path, init] of [first, history]) {
    assert.ok(path.startsWith('/test-ingress/api/activity?'));
    const params = new URLSearchParams(path.split('?')[1]);
    assert.equal(params.get('objective_id'), 'objective #1');
    assert.equal(params.get('in_app_only'), 'true');
    assert.equal(params.has('priority'), false);
    assert.equal(init.cache, 'no-store');
    assert.equal(init.signal, signal);
  }
  const oldest = new URLSearchParams(first[0].split('?')[1]);
  assert.equal(oldest.get('created_after'), '125.5');
  assert.equal(oldest.get('order'), 'oldest');
  assert.equal(oldest.get('limit'), '1');
  assert.equal(oldest.has('before'), false);
  const newest = new URLSearchParams(history[0].split('?')[1]);
  assert.equal(newest.get('before'), cursor);
  assert.equal(newest.has('created_after'), false);
  assert.equal(newest.has('order'), false);
});
test('a same-name activity, simulated receipt and older event cannot satisfy an in-app test', () => {
  const item = { id: 'b'.repeat(64), title: 'Garagem', objective_id: 'one', show_in_app: true, created_at: 123.5 };
  assert.equal(activity.matchesActivityNotice(item, 'one', 123.5), true);
  for (const patch of [{objective_id: 'two'}, {show_in_app: false}, {show_in_app: undefined},
    {created_at: 123.4}, {id: 'notification-1'}]) {
    assert.equal(activity.matchesActivityNotice({...item, ...patch}, 'one', 123.5), false);
  }
});
test('trajectory partitions participants and clocks without changing evidence', () => {
  const document = {evidence: {
    later:{participant_id:'a',clock_domain:'first',observed_at:12,gap:true},
    other:{participant_id:'b',clock_domain:'first',observed_at:5},
    incomparable:{participant_id:'a',clock_domain:'second',observed_at:1},
    earlier:{participant_id:'a',clock_domain:'first',observed_at:10},
  }};
  const original = JSON.stringify(document);
  const values = activity.participantEvidence(document,'a');
  assert.equal(values.map(([id]) => id).join(','), 'earlier,later,incomparable');
  assert.equal(values[1][1].gap,true);
  assert.equal(JSON.stringify(document), original);
});
test('privacy and conflict responses have distinct user states', () => {
  for (const [status, expected] of [[410,'expired'],[403,'unavailable'],[404,'unavailable'],[401,'unavailable'],[409,'changed'],[500,'failed']]) {
    assert.equal(activity.activityError({status}),expected);
  }
  assert.equal(activity.activityError({ status: 410, message: 'deleted' }), 'deleted');
  assert.equal(activity.activityError({ status: 410, message: 'expired' }), 'timeExpired');
  assert.equal(activity.activityError({ status: 410, message: 'unrecognized server detail' }), 'expired');
  assert.equal(activity.activityError({ status: 404, message: 'deleted' }), 'unavailable');
});
const {activityTranslations} = load('../src/ui/notifications/activityTranslations.ts');
const labels = load('../src/ui/notifications/activityLabels.ts');
const react = require('react');
const empty = { en: {}, 'pt-BR': {} };
const { i18n } = load('../src/util/i18n.ts', {
  react,
  '../ui/screens/pipelines/metricsTranslations': { metricsTranslations: empty },
  '../ui/screens/pipelines/flowListTranslations': { flowListTranslations: empty },
  '../ui/activity/captureTranslations': { captureTranslations: empty },
  '../ui/activity/spatialTranslations': { spatialTranslations: empty },
  './pipelineOperatorTranslations': { pipelineOperatorTranslations: empty },
  '../ui/streams/inspectionTranslations': { inspectionTranslations: empty },
  '../ui/notifications/activityTranslations': { activityTranslations },
});
test('activity text is complete in Portuguese and English', () => {
  assert.deepEqual(Object.keys(activityTranslations.en).sort(), Object.keys(activityTranslations['pt-BR']).sort());
  assert.ok(Object.values(activityTranslations.en).every(value => value.trim()));
  assert.ok(Object.values(activityTranslations['pt-BR']).every(value => value.trim()));
  const placeholders = value => (value.match(/{{[^}]+}}/g) || []).sort();
  for (const [key, value] of Object.entries(activityTranslations.en)) {
    assert.deepEqual(placeholders(value), placeholders(activityTranslations['pt-BR'][key]), key);
  }
});
test('notification dates use the selected locale and observation durations use the correct units', () => {
  const instant = Date.UTC(2026, 11, 12, 19, 2, 41) / 1000;
  assert.equal(labels.activityDate('en', NaN), '—');
  for (const locale of ['pt-BR', 'en']) {
    i18n.setLocale(locale);
    const pt = locale === 'pt-BR';
    assert.equal(labels.activityDate(locale, instant), new Date(instant * 1000).toLocaleString(locale, {dateStyle:'medium',timeStyle:'medium'}));
    assert.equal(labels.activityMeasure(i18n.t, locale, 0, 'day'), pt ? '0 dias' : '0 days');
    assert.equal(labels.activityMeasure(i18n.t, locale, 1, 'day'), pt ? '1 dia' : '1 day');
    assert.equal(labels.activityMeasure(i18n.t, locale, 1, 'second'), pt ? '1 segundo' : '1 second');
    assert.equal(labels.activityMeasure(i18n.t, locale, 1.25, 'second'), pt ? '1,25 segundos' : '1.25 seconds');
    assert.equal(labels.activityNumber(locale, 2, 2), pt ? '2,00' : '2.00');
    assert.equal(labels.activityState(i18n.t, {status:'UPDATE',observation_state:'interrupted'}), pt ? 'Observação interrompida' : 'Observation interrupted');
    assert.equal(labels.activityState(i18n.t, {status:'unexpected'}), pt ? 'Estado indisponível' : 'Status unavailable');
  }
});
test('saved camera labels remain literal, even with placeholders and same-name sources on another camera', () => {
  const entry = {camera_id:'cam-1', source_id:'source-1'};
  const sources = [
    {...entry, camera_id:'cam-2', camera_name:'Other camera', source_name:'Wide'},
    {...entry, camera_name:'Portão', source_name:'Wide'},
  ];
  i18n.setLocale('pt-BR');
  assert.equal(labels.activitySourceLabel(i18n.t, entry, sources), 'Câmera Portão · Fonte Wide');
  const saved = {...entry, camera_name:'Leste {{source}}', source_name:'$& · HD'};
  assert.equal(labels.activitySourceLabel(i18n.t, saved, sources), 'Câmera Leste {{source}} · Fonte $& · HD');
  i18n.setLocale('en');
  assert.equal(labels.activitySourceLabel(i18n.t, saved, sources), 'Camera Leste {{source}} · Source $& · HD');
  assert.equal(labels.activitySourceLabel(i18n.t, entry, []), 'Unnamed source');
});
const { renderToStaticMarkup } = require('react-dom/server');
const imports = { react, 'react/jsx-runtime':require('react/jsx-runtime'), '../../util/i18n':{ i18n }, './activityLabels':labels };
test('switching languages updates notification instructions, accessible region and participant count without translating the place', () => {
  const { AutomaticNotice } = load('../src/ui/notifications/AutomaticNotice.tsx', imports);
  const { ActivitySummary } = load('../src/ui/notifications/ActivityView.tsx', imports);
  const notice = react.createElement(AutomaticNotice, {
    intent: {id:'one',requested:true}, activity:{state:'active'}, observing:true, startedAt:125, place:'Entrada {{place}} & Café',
  });
  const summary = react.createElement(ActivitySummary, {notification:{payload:{data:{occurrence:{
    participants:{one:{}}, status:'CLOSE', observation_state:'interrupted',
  }}}}});
  for (const locale of ['pt-BR', 'en', 'pt-BR']) {
    i18n.setLocale(locale);
    const html = renderToStaticMarkup(notice);
    const pt = locale === 'pt-BR';
    assert.ok(html.includes('lang="' + locale + '"'));
    assert.ok(html.includes('aria-label="' + (pt ? 'Avisos de ' : 'Notifications for ') + 'Entrada {{place}} &amp; Café"'));
    assert.ok(html.includes((pt ? 'Entre na área ' : 'Walk through ') + 'Entrada {{place}} &amp; Café'));
    assert.ok(html.includes((pt ? 'Ver avisos de ' : 'View notifications for ') + 'Entrada {{place}} &amp; Café'));
    assert.ok(renderToStaticMarkup(summary).includes(pt ? '1 participante · Encerrada' : '1 participant · Closed'));
  }
});

test('the selected camera, area and calendar dates survive a language change in history', () => {
  const { HistoryLocationFilter } = load('../src/ui/notifications/HistoryLocationFilter.tsx', imports);
  const { HistoryPeriodFilter } = load('../src/ui/notifications/HistoryPeriodFilter.tsx', {
    ...imports, '../Icon': { Icon: () => null }, '../../util/notificationPeriod':load('../src/util/notificationPeriod.ts'),
  });
  const filter = { dataFilter:{camera_id:'cam',area_id:'area'}, period:{preset:'custom',start:'2026-12-01',end:'2026-12-12'} };
  const locations = { options:[[{value:'cam',label:'Garagem & Pátio'}],[{value:'area',label:'Faixa {{local}}'}]],failed:[false,false] };
  for (const locale of ['pt-BR','en']) {
    i18n.setLocale(locale);
    const places = renderToStaticMarkup(react.createElement(HistoryLocationFilter, {filter,locations}));
    assert.ok(places.includes(locale === 'en' ? 'Camera and area' : 'Câmera e área'));
    assert.ok(places.includes('value="cam" selected="">Garagem &amp; Pátio'));
    assert.ok(places.includes('value="area" selected="">Faixa {{local}}'));
    const period = renderToStaticMarkup(react.createElement(HistoryPeriodFilter, {filter}));
    assert.ok(period.includes('value="2026-12-01"') && period.includes('value="2026-12-12"'));
    assert.ok(period.includes('lang="' + locale + '"'));
    assert.ok(period.includes(new Intl.DateTimeFormat(locale, {timeZoneName:'longGeneric'}).formatToParts().find(item => item.type === 'timeZoneName').value));
  }
});

test('private evidence expiry clears the real activity view before event expiry without a retry loop', async () => {
  const source = ts.createSourceFile('ActivityView.tsx', fs.readFileSync(path.resolve(__dirname, '../src/ui/notifications/ActivityView.tsx'), 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  let effect;
  function visit(node) {
    if (ts.isCallExpression(node) && node.expression.getText(source) === 'useEffect'
      && node.arguments[0].getText(source).includes('getActivity(')) effect = node.arguments[0].getText(source);
    ts.forEachChild(node, visit);
  }
  visit(source); assert.ok(effect);
  let now = 1000000, view, refreshes = 0, calls = 0, sequence = 0;
  const timers = new Map();
  const response = { occurrence: { expires_at: 1060, artifacts: [{ expires_at: 1010 }], participants: { private: { name: 'Synthetic private name' } } } };
  const context = {
    key: 'selected', identifier: 'a'.repeat(64), AbortController, Date: { now: () => now },
    setView: value => { view = value; }, setConfirmation() {}, setMutationError() {},
    setRefresh: update => { refreshes = update(refreshes); },
    getActivity: async () => { calls++; return response; },
    document: { visibilityState: 'visible', addEventListener() {}, removeEventListener() {} },
    window: { addEventListener() {}, removeEventListener() {} },
    setTimeout: (callback, delay) => { const id = ++sequence; timers.set(id, { callback, delay }); return id; },
    clearTimeout: id => timers.delete(id), isAbortError: () => false, activityError: () => 'failed',
  };
  vm.runInNewContext(ts.transpileModule('this.execute = ' + effect, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText, context);
  const cleanup = context.execute(); await Promise.resolve(); await Promise.resolve();
  assert.equal(view.data, response); assert.equal(timers.size, 1);
  const timer = [...timers.values()][0]; assert.equal(timer.delay, 10000);
  now = 1010000; timer.callback();
  assert.equal(view.data, null); assert.equal(view.error, null); assert.equal(refreshes, 1);
  cleanup();
  const nextCleanup = context.execute(); await Promise.resolve(); await Promise.resolve();
  assert.equal(view.data, null); assert.equal(view.error, 'changed');
  assert.equal(timers.size, 0); assert.equal(refreshes, 1); assert.equal(calls, 2);
  nextCleanup();
});

test('visit labels distinguish present and previous views, preserve the recorded name and hide internal identifiers', () => {
  const occurrence = {
    status: 'UPDATE', origins: [['a','one'],['b','two']], active_origins: [['b','two']],
    evidence: { first: {camera_id:'a', source_id:'one', camera_name:'Portão'} },
  };
  const sources = [{camera_id:'b', source_id:'two', camera_name:'Garagem'}];
  i18n.setLocale('pt-BR');
  const views = labels.activityOriginLabels(i18n.t, occurrence, sources);
  assert.equal(views.all.join(', '), 'Câmera Portão, Câmera Garagem');
  assert.equal(views.active.join(', '), 'Câmera Garagem');
  for (const patch of [{status:'CLOSE'}, {observation_state:'interrupted'}]) {
    assert.equal(labels.activityOriginLabels(i18n.t, {...occurrence,...patch}, sources).active.length, 0);
  }
  assert.equal(labels.activityOriginLabels(i18n.t, occurrence).active.join(', '), 'Fonte sem nome');
});

test('history explains a confirmed exit, an inconclusive end and an interrupted observation without a made-up duration', () => {
  const occurrence = {
    id: 'a'.repeat(64), status: 'CLOSE', observation_state: 'interrupted', close_reason:'inconclusive',
    started_at: 1, last_observed_at: 8, duration_status:'interrupted', duration_seconds: null,
    coverage:{gaps:true, samples_truncated:true}, visit_update_sequence: 4, initial_inventory: true,
    participants: {}, evidence: {}, artifacts: [], enrichments: [],
    retention: {event_text:{}, images:{}, private_identity:{}, diagnostics:{}, video:{}},
  };
  const notification = {id:'notification', type:'occurrences.activity', updatedAt:3, payload:{occurrence_id:occurrence.id}};
  const data = {occurrence, permissions:{manage:false}, revisions:[], deliveries:[]};
  const { ActivityView } = load('../src/ui/notifications/ActivityView.tsx', {
    ...imports, '../../util/activity':activity, './ActivitySequence':{ActivitySequence:()=>null},
    react:{ ...react, useState(value) {
      return react.useState(value?.key ? {...value, data} : value);
    }},
  });
  const render = () => renderToStaticMarkup(react.createElement(ActivityView, {notification}));
  for (const locale of ['pt-BR','en']) {
    i18n.setLocale(locale);
    occurrence.close_reason = 'inconclusive';
    occurrence.continuity_uncertain = false;
    const html = render();
    for (const key of ['activity.initialInventory', 'activity.reason_inconclusive', 'activity.duration_interrupted',
      'activity.sampleLimit', 'activity.gap']) assert.ok(html.includes(i18n.t(key)), key);
    assert.ok(html.includes(locale === 'pt-BR' ? 'Última confirmação · 7 segundos' : 'Last confirmation · 7 seconds'));
    occurrence.close_reason = 'left_area';
    occurrence.continuity_uncertain = true;
    const exit = render();
    assert.ok(exit.includes(i18n.t('activity.reason_left_area')));
    assert.ok(exit.includes(i18n.t('activity.continuityUncertain')));
    assert.ok(!exit.includes(i18n.t('activity.initialInventory')));
  }
});

test('a direct notification drops the live indicator during an observation gap and reports it on resumption', () => {
  const { builtinNotificationRenderers } = load('../src/ui/notifications/pipelinesNotifications.tsx', {
    ...imports, '@toposync/plugin-api': {resolveToposyncUrl: value => value}, './ActivityView': {}, './activityOverlay': {},
  });
  const renderer = builtinNotificationRenderers.find(item => item.type === 'pipelines.event');
  const render = state => renderToStaticMarkup(renderer.render({
    type:'pipelines.event', payload:{status:'open', realtime:true, event:{
      observation_state:state, gap:true, duration_status:'interrupted', duration_seconds:null,
    }},
  }));
  for (const locale of ['pt-BR','en']) {
    i18n.setLocale(locale);
    const interrupted = render('interrupted');
    assert.ok(interrupted.includes(i18n.t('activity.interrupted')));
    assert.ok(!interrupted.includes('notificationLivePip'));
    const resumed = render('observing');
    assert.ok(resumed.includes(i18n.t('activity.gap')));
    assert.ok(resumed.includes('notificationLivePip'));
  }
});
