const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

// Exercise the actual save handlers and editor JSX in memory. This deliberately
// does not mount routing, polling effects, network clients or the graph canvas.
const filename = path.resolve(__dirname, "../src/ui/screens/PipelinesScreen.tsx");
const source = fs.readFileSync(filename, "utf8");
const ast = ts.createSourceFile(filename, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
const handlers = {};
const feedback = source.slice(source.indexOf("const remoteIssueMessages ="), source.indexOf("function processingServerLabel"))
  + source.slice(source.indexOf("const activationError ="), source.indexOf("const pipelineIngestNotices ="));
let editorExpression;
function visit(node) {
  if (ts.isVariableDeclaration(node) && ["resolveGraphFromActiveMode", "validateResolvedGraph", "handleSave", "applyTopologyGraphChange", "pipelineStorageLimitBytes", "updatePipelineStorageLimitBytes"].includes(node.name.getText(ast))) {
    handlers[node.name.getText(ast)] = node.initializer.getText(ast);
  }
  if (ts.isConditionalExpression(node) && node.condition.getText(ast) === "isAggregateHome" && node.getText(ast).includes('className="pipelinesEditorInner"')) {
    editorExpression = node.getText(ast);
  }
  ts.forEachChild(node, visit);
}
visit(ast);
assert.ok(editorExpression, "editor render branch must be located");
for (const name of ["resolveGraphFromActiveMode", "validateResolvedGraph", "handleSave"]) assert.ok(handlers[name], name);
const compile = (code) => ts.transpileModule(code, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.React },
}).outputText;

const graph = { nodes: [{ id: "unsaved-detector", operator: "vision.detect", config: { model_id: "rfdetr_det_medium" } }], edges: [] };

test("saving an interactive branching graph preserves every link and node field", async () => {
  const { context } = harness();
  const branching = {
    schema_version: 2, uid: "branched", revision: 4,
    nodes: ["source", "area", "notify"].map((id) => ({ id, uid: `uid-${id}`, operator: id, config: { preserved: true } })),
    edges: ["area", "notify"].map((id) => ({
      uid: `source-${id}`, from: { node: "source", port: "out" }, to: { node: id, port: "in" },
      queue: { max_items: 8, drop_policy: "block" }, backpressure: { mode: "pause_upstream" },
      traffic: { modality: "data.event", semantic_class: "event", continuous: false },
    })), limits: { preserved: true }, layout: { source: { x: 10, y: 20 } }, meta: { recipe: "vehicle" },
  };
  context.mode = "interactive";
  context.interactiveWarning = "Legacy linear builder cannot represent this graph";
  context.interactiveGraph = { graph: { nodes: [], edges: [] } };
  context.draft.graph = branching;
  await context.handleSave();
  assert.equal(context.error, null);
  assert.equal(context.putCalls.length, 1);
  assert.deepEqual(context.putCalls[0].updated.graph, branching);
  context.compilePipeline = async () => ({ alerts: [{ severity: "error", code: "invalid", message: "Invalid graph" }] });
  await context.handleSave();
  assert.equal(context.putCalls.length, 1, "Preserving topology must not bypass compilation validation");
});

function harness({ validationFailure = false, saveFailure = false, draftPresent = true } = {}) {
  const noop = () => {};
  const context = {
    useCallback: (callback) => callback, useMemo: (callback) => callback(),
    React, Date, isAggregateHome: false, loading: false, error: null,
    reviewingFlow: false, editingFlow: null, reviewGraph: graph,
    draft: draftPresent ? { name: "unsaved-pose", enabled: true, processing_server_id: "local", graph: { nodes: [], edges: [] } } : null,
    selected: { enabled: true }, executionObservation: null,
    cameraDraft: undefined, preparingHumanMotion: false, setPreparingHumanMotion: noop, operators: [],
    mode: "json", graphText: JSON.stringify(graph), topologyGraph: graph, topologyDirty: true,
    isDraftReadOnly: false, isPythonLocked: false, pythonText: "", interactiveWarning: null,
    recommendations: [], recommendationsError: null, recommendationsLoading: false,
    selectedServerStatus: null, selectedServerIssues: [], selectedServerStatusLoading: false,
    servers: [{ id: "local" }], pipelineIngestNotices: [], operatorsById: {}, camerasIndex: { cameras: [] },
    operatorPanels: {}, reviewPanels: [], assistants: [], runtimeGraphInfo: null, selectedRuntimeGraphInfo: null, topologyRuntimeStatus: {},
    topologyValidationLoading: false, topologyValidationError: null, topologyValidationSuccessAt: null,
    interactiveSteps: [], telemetryResetNonce: 0, telemetryResetting: false, pipelineStorageLimitBytes: 0,
    onOpenProcessingServers: noop, openTelemetryFieldInspector: noop, applyTopologyGraphChange: noop,
    validateActiveGraph: noop, discardTopologyChanges: noop, resetTelemetryAndStats: noop,
    updatePipelineStorageLimitBytes: noop, setDuplicateOpen: noop, handleDelete: noop,
    TopologyView: () => React.createElement("div", { "data-testid": "topology" }),
    PipelineActivityHistory: () => null, notificationDetailPanels: [],
    PipelineTelemetryOverviewCard: () => null, PipelineStorageCard: () => null, PipelineInspectionPanel: () => null,
    t: (key) => key,
    isRecord: (value) => value !== null && typeof value === "object" && !Array.isArray(value),
    safeJsonParse: (text) => ({ ok: true, data: JSON.parse(text) }),
    localizePipelineAlert: (alert) => alert,
    pipelineAlertSeverityLabel: (severity) => severity,
    jsonPretty: (value) => JSON.stringify(value), emptyGraph: () => ({ nodes: [], edges: [] }),
    sortPipelinesForDisplay: (value) => value, setPipelines: noop,
    compilePipeline: async () => ({ alerts: validationFailure ? [{ severity: "error", code: "model_missing", message: "Measured model file is missing" }] : [] }),
    putCalls: [],
  };
  context.putPipeline = async (name, updated) => {
    context.putCalls.push({ name, updated });
    if (saveFailure) throw new Error("Save request rejected");
    return updated;
  };
  context.saving = false;
  context.conflictDraft = null;
  context.AbortSignal = AbortSignal;
  for (const field of ["mode", "saving", "conflictDraft", "error", "draft", "graphText", "topologyDirty", "topologyValidationLoading", "topologyValidationError", "topologyValidationSuccessAt", "recommendations", "recommendationsError"]) {
    context[`set${field[0].toUpperCase()}${field.slice(1)}`] = (value) => {
      context[field] = typeof value === "function" ? value(context[field]) : value;
    };
  }
  vm.createContext(context);
  vm.runInContext(compile(Object.entries(handlers).map(([name, initializer]) => `${name} = ${initializer};`).join("\n")), context);
  const render = (expression = editorExpression) => {
    vm.runInContext(compile(`{ ${feedback} rendered = (${expression}); }`), context);
    return context.rendered;
  };
  return { context, render };
}

test("storage budget survives saving and reopening a graph with unsaved topology edits", async () => {
  const { context } = harness();
  const activeGraph = { ...structuredClone(graph), limits: { storage_max_bytes: 4 * 1024 ** 3, max_inflight: 7 } };
  context.topologyGraph = activeGraph;
  context.graphText = JSON.stringify(activeGraph);
  context.topologyDirty = false;
  context.updatePipelineStorageLimitBytes(12.5 * 1024 ** 3);
  assert.equal(context.topologyDirty, true);
  await context.handleSave();
  const saved = context.putCalls[0].updated.graph;
  assert.equal(saved.limits.storage_max_bytes, 12.5 * 1024 ** 3);
  assert.equal(saved.limits.max_inflight, 7);
  assert.deepEqual(JSON.parse(JSON.stringify(saved.nodes)), graph.nodes);
  assert.equal(activeGraph.limits.storage_max_bytes, 4 * 1024 ** 3, "Editing must not mutate the source graph");
  context.topologyGraph = JSON.parse(context.graphText);
  vm.runInContext(compile(`pipelineStorageLimitBytes = ${handlers.pipelineStorageLimitBytes};`), context);
  assert.equal(context.pipelineStorageLimitBytes, 12.5 * 1024 ** 3);
});

test("storage budget display and removal use the active graph and preserve other limits", async () => {
  const { context } = harness();
  context.draft.graph.limits = { storage_max_bytes: 4 * 1024 ** 3 };
  context.topologyGraph = { ...structuredClone(graph), limits: { storage_max_bytes: 8 * 1024 ** 3, max_inflight: 7 } };
  context.graphText = JSON.stringify(context.topologyGraph);
  vm.runInContext(compile(`pipelineStorageLimitBytes = ${handlers.pipelineStorageLimitBytes};`), context);
  assert.equal(context.pipelineStorageLimitBytes, 8 * 1024 ** 3);
  context.updatePipelineStorageLimitBytes(null);
  await context.handleSave();
  assert.deepEqual(JSON.parse(JSON.stringify(context.putCalls[0].updated.graph.limits)), { max_inflight: 7 });
});

test("storage budget still saves for an interactive branching graph", async () => {
  const { context } = harness();
  context.mode = "interactive";
  context.interactiveWarning = "Branching graph";
  context.draft.graph = structuredClone(graph);
  context.topologyGraph = context.draft.graph;
  context.updatePipelineStorageLimitBytes(8 * 1024 ** 3);
  await context.handleSave();
  assert.equal(context.putCalls[0].updated.graph.limits.storage_max_bytes, 8 * 1024 ** 3);
});

function elements(root) {
  if (!root || typeof root !== "object") return [];
  if (Array.isArray(root)) return root.flatMap(elements);
  return [root, ...elements(root.props?.children)];
}

test("review panels keep diagnostics collapsed without hiding the header activation control", () => {
  const { context, render } = harness();
  context.reviewPanels = [{ id: "review", supports: () => true, render: () => React.createElement("p", null, "Review fixture") }];
  const nodes = elements(render());
  const advanced = nodes.find(node => node.props?.className === "pipelinesAdvancedEditor");
  assert.equal(advanced.props.open, undefined);
  assert.ok(!elements(advanced).some(node => node.props?.id === "pipeline-enabled"));
  const header = nodes.find(node => node.props?.className === "pipelinesEditorHeader");
  assert.equal(elements(header).filter(node => node.props?.id === "pipeline-enabled").length, 1);
});

function assertEditorPreserved(tree, context) {
  const nodes = elements(tree);
  assert.ok(nodes.some((node) => node.props?.className === "pipelinesEditorInner"));
  const canvas = nodes.find((node) => node.type === context.TopologyView);
  assert.ok(canvas, "graph editor remains rendered");
  assert.equal(JSON.stringify(canvas.props.graph), JSON.stringify(graph));
  assert.equal(canvas.props.graphText, context.graphText);
  assert.equal(canvas.props.editable, true);
  assert.equal(canvas.props.dirty, true);
  assert.ok(nodes.some((node) => node.type === "button" && React.Children.toArray(node.props.children).includes("core.actions.save") && !node.props.disabled));
  for (const id of ["pipeline-enabled", "pipeline-processing-server"]) {
    const control = nodes.find((node) => node.props?.id === id);
    assert.ok(control, id);
    assert.equal(control.props.disabled, false);
    assert.equal(typeof control.props.onChange, "function");
  }
}

for (const failure of ["validationFailure", "saveFailure"]) {
  test(`${failure}: failed save keeps draft, graph, editable controls and an announced error`, async () => {
    const { context, render } = harness({ [failure]: true });
    const draftBefore = context.draft;
    const textBefore = context.graphText;
    assertEditorPreserved(render(), context);
    await context.handleSave();
    assert.equal(context.draft, draftBefore, "failed save must not replace or clear the draft");
    assert.equal(context.graphText, textBefore, "unsaved graph text survives");
    assert.equal(context.topologyDirty, true);
    assert.equal(context.putCalls.length, failure === "saveFailure" ? 1 : 0);
    const tree = render();
    assertEditorPreserved(tree, context);
    const alert = elements(tree).find((node) => node.props?.role === "alert");
    assert.ok(alert, "error must have an alert role without removing the editor");
    assert.ok(renderToStaticMarkup(alert).includes(context.error));
    const html = renderToStaticMarkup(tree);
    assert.match(html, /role="alert"/);
    assert.match(html, /id="pipeline-processing-server"/);
    assert.match(html, /data-testid="topology"/);
  });
}

test("load error without a draft still blocks the editor", () => {
  const { context, render } = harness({ draftPresent: false });
  context.error = "Load failed";
  const html = renderToStaticMarkup(render());
  assert.match(html, /Load failed/);
  assert.doesNotMatch(html, /pipelinesEditorInner|data-testid="topology"|pipeline-enabled/);
});

test("negative control: the former unconditional error branch loses controls", () => {
  assert.ok(editorExpression.includes("error && !draft"));
  const { context, render } = harness();
  context.error = "Save rejected";
  const formerBranch = editorExpression.replace("error && !draft", "error");
  assert.throws(() => assertEditorPreserved(render(formerBranch), context));
  assertEditorPreserved(render(), context);
});

test("Python save respects existing diagnostics without compiling twice or losing the source", async () => {
  for (const severity of ["error", "warning"]) {
    const { context } = harness();
    context.mode = "python";
    context.pythonText = 'PIPELINE = vision.detect(model_id="unavailable")';
    const originalSource = context.pythonText;
    let compilations = 0;
    context.compilePipelinePython = async () => {
      compilations += 1;
      return { graph, alerts: [{ severity, code: "model_missing", message: "Model file is missing" }] };
    };
    context.compilePipeline = async () => { throw new Error("Already compiled Python graph"); };
    await context.handleSave();
    assert.equal(compilations, 1);
    assert.equal(context.pythonText, originalSource);
    assert.equal(context.putCalls.length, severity === "error" ? 0 : 1);
    if (severity === "error") assert.equal(context.error, "Model file is missing");
  }
});

test("unsaved enable and disable choices retain an explicit statement of the stored state", () => {
  const { context, render } = harness();
  for (const enabled of [true, false]) {
    context.selected.enabled = !enabled;
    context.draft.enabled = enabled;
    const html = renderToStaticMarkup(render());
    assert.match(html, new RegExp(enabled ? "activation_pending" : "deactivation_pending"));
    assert.doesNotMatch(html, /execution_unknown/);
  }
});

for (const mode of ["json", "python"]) {
  for (const code of ["model_missing", "processing_server_unavailable", "operator_diagnostics_failed"]) {
    test(`${mode}: ${code} allows a disabled draft without approving validation`, async () => {
      const { context, render } = harness();
      context.mode = mode;
      context.draft.enabled = false;
      context.selected.enabled = false;
      context.pythonText = 'PIPELINE = core.synthetic_source() | vision.detect(model_id="absent")';
      const alert = { code, severity: code === "operator_diagnostics_failed" ? "warning" : "error", message: "Prerequisite unavailable" };
      context.compilePipeline = async () => ({ graph, alerts: [alert] });
      context.compilePipelinePython = context.compilePipeline;
      await context.handleSave();
      assert.equal(context.putCalls.length, 1);
      assert.equal(context.putCalls[0].updated.enabled, false);
      assert.equal(context.topologyDirty, false);
      assert.equal(context.topologyValidationError, alert.message);
      assert.equal(context.topologyValidationSuccessAt, null);
      assert.equal(context.error, null);
      assert.match(renderToStaticMarkup(render()), /disabled_with_issues/);

      context.draft.enabled = true;
      await context.handleSave();
      assert.equal(context.putCalls.length, 1, "The same prerequisite must prevent activation");
      assert.equal(context.error, alert.message);
    });
  }
}

test("a disabled draft still requires a structurally compilable graph", async () => {
  const { context } = harness();
  context.draft.enabled = false;
  context.compilePipeline = async () => { throw new Error("Missing input port"); };
  await context.handleSave();
  assert.equal(context.putCalls.length, 0);
  assert.equal(context.error, "Missing input port");
});

test("only the selected enabled pipeline's current activation error proves blocked execution", () => {
  const { context, render } = harness();
  const state = () => renderToStaticMarkup(render());
  context.runtimeGraphInfo = { status: { activation_errors: { "other-flow": "Unavailable" } } };
  assert.match(state(), /execution_unknown/);
  assert.doesNotMatch(state(), /execution_blocked/);
  context.runtimeGraphInfo.status.activation_errors[context.draft.name] = "Unavailable";
  assert.match(state(), /execution_blocked/);
  assert.doesNotMatch(state(), /execution_unknown/);
  context.runtimeGraphInfo = null;
  assert.match(state(), /execution_unknown/);
  context.runtimeGraphInfo = { status: { activation_errors: { [context.draft.name]: "Unavailable" } } };
  context.draft.enabled = false;
  assert.match(state(), /deactivation_pending/);
  assert.doesNotMatch(state(), /execution_blocked/);
  context.selected.enabled = false;
  assert.doesNotMatch(state(), /execution_blocked|execution_unknown/);
});

test('revision conflict retains draft and offers recovery without retrying the write', async () => {
  const { context, render } = harness();
  context.draft.revision = 'a'.repeat(64);
  context.putPipeline = async (name, value) => {
    context.putCalls.push({ name, value });
    throw new Error('pipeline_revision_conflict');
  };
  await context.handleSave();
  assert.equal(context.saving, false);
  assert.equal(context.putCalls[0].value.revision, 'a'.repeat(64));
  assert.equal(context.error, 'core.ui.pipelines.save_conflict');
  assert.deepEqual(JSON.parse(JSON.stringify(context.conflictDraft.graph)), graph);
  assert.equal(context.graphText, JSON.stringify(graph));
  const preserved = context.conflictDraft;
  const rendered = render();
  const textarea = elements(rendered).find(element => element.type === 'textarea' && element.props.readOnly);
  assert.equal(JSON.parse(textarea.props.value).revision, 'a'.repeat(64));
  const button = elements(rendered).find(element => element.type === 'button' && element.props.children === 'core.ui.pipelines.conflict_reload');
  assert.ok(button);
  const latest = { ...context.draft, revision: 'b'.repeat(64), graph: { nodes: [{ id: 'winner' }], edges: [] } };
  context.getPipeline = async () => latest;
  context.setPipelines = updater => { context.loaded = updater([context.draft])[0]; };
  await button.props.onClick();
  assert.equal(context.loaded, latest);
  assert.equal(context.conflictDraft, preserved, 'Loading latest must retain the rejected snapshot');
  assert.equal(context.putCalls.length, 1, 'Recovery never retries a stale write');
  assert.equal(context.error, null);
  assert.equal(context.saving, false);
});

test('saving is bounded by one active handler and releases editor after failure', async () => {
  const { context } = harness();
  let release;
  context.compilePipeline = () => new Promise(resolve => { release = resolve; });
  const pending = context.handleSave();
  assert.equal(context.saving, true);
  await context.handleSave();
  assert.equal(context.putCalls.length, 0);
  release({ alerts: [] });
  await pending;
  assert.equal(context.putCalls.length, 1);
  assert.equal(context.saving, false);
  context.compilePipeline = async () => { throw new Error('Timed out'); };
  await context.handleSave();
  assert.equal(context.saving, false);
  assert.equal(context.error, 'Timed out');
});
