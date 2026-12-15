const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");
const React = require("react");

const filename = path.resolve(__dirname, "../src/ui/screens/CompositionEditorScreen.tsx");
const nodes = tree => !tree || typeof tree !== "object" ? [] : Array.isArray(tree) ? tree.flatMap(nodes)
  : [tree, ...nodes(tree.props?.children)];

function harness(width, { elements = [], elementTypesById = {}, elementEditorPanels = [], ...overrides } = {}) {
  let cursor = 0, focused = 0;
  const state = [];
  const hooks = { ...React,
    useState(initial) {
      const index = cursor++;
      if (!(index in state)) state[index] = typeof initial === "function" ? initial() : initial;
      return [state[index], value => { state[index] = typeof value === "function" ? value(state[index]) : value; }];
    },
    useRef(initial) {
      const index = cursor++;
      return state[index] ??= { current: initial };
    },
    useEffect() {}, useMemo: factory => factory(), useCallback: callback => callback,
  };
  function Viewport2D() {}
  const context = { exports: {}, window: { matchMedia: () => ({ matches: width <= 800 }) },
    localStorage: { getItem: () => null }, require(name) {
      if (name === "react") return { ...hooks, default: { ...hooks, useLayoutEffect() {} } };
      if (name === "react/jsx-runtime") return require(name);
      if (name.endsWith("/i18n")) return {
        i18n: { useI18n: () => ({ locale: "pt-BR", t: key => key }) },
        resolveLocalizedString: value => typeof value === "string" ? value : value?.key ?? "",
      };
      if (name.endsWith("/Viewport2D")) return { Viewport2D };
      if (name.endsWith("/measurementLineElementType")) return { MEASUREMENT_LINE_ELEMENT_TYPE_ID: "measure" };
      return new Proxy({}, { get: () => () => null });
    },
  };
  vm.createContext(context);
  vm.runInContext(ts.transpileModule(fs.readFileSync(filename, "utf8"), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText, context);
  const props = { elements, elementTypesById, elementEditorPanels, editorTools: [], fileDropHandlers: [], activeCompositionId: "room", compositions: [], ...overrides };
  const render = () => { cursor = 0; return context.exports.CompositionEditorScreen(props); };
  const find = predicate => nodes(render()).find(predicate);
  const toggle = () => find(node => node.props?.["aria-controls"] === "composition-editor-controls");
  toggle().ref.current = { focus: () => { focused += 1; } };
  return { props, render, find, toggle, focused: () => focused,
    panel: () => find(node => node.props?.id === "composition-editor-controls"),
    viewport: () => find(node => node.type === Viewport2D),
  };
}

test("mobile controls release the canvas and preserve tool, selection and focus through reopening and Escape", () => {
  const h = harness(390);
  assert.equal(h.toggle().props["aria-expanded"], false);
  assert.equal(h.panel().props.hidden, true);
  assert.match(h.render().props.className, /isControlsCollapsed/);
  h.viewport().props.onSelectElements(["object"]);
  h.toggle().props.onClick();
  assert.equal(h.panel().props.hidden, false);
  h.find(node => node.key === "core.select").props.onClick();
  assert.equal(h.viewport().props.interactionMode, "select");
  assert.equal(h.panel().props.hidden, true);
  assert.equal(h.focused(), 1);
  h.toggle().props.onClick();
  let prevented = false, stopped = false;
  h.panel().props.onKeyDown({ key: "Escape", preventDefault() { prevented = true; }, stopPropagation() { stopped = true; } });
  assert.equal(prevented && stopped, true);
  assert.equal(h.panel().props.hidden, true);
  assert.deepEqual(h.viewport().props.selectedElementIds, ["object"]);
  assert.equal(h.viewport().props.interactionMode, "select");
  assert.equal(h.focused(), 2);
});

test("desktop keeps tools open after selection; native Space activation does not reach canvas shortcuts", () => {
  const h = harness(1280);
  assert.equal(h.panel().props.hidden, false);
  h.find(node => node.key === "core.select").props.onClick();
  assert.equal(h.panel().props.hidden, false);
  const topbar = h.find(node => node.props?.className === "overlayTopRight");
  let stopped = 0;
  for (const handler of [topbar.props.onKeyDown, topbar.props.onKeyUp]) handler({ key: " ", stopPropagation() { stopped += 1; } });
  assert.equal(stopped, 2);
  h.toggle().props.onClick();
  assert.equal(h.panel().props.hidden, true);
  assert.equal(h.viewport().props.interactionMode, "select");
});

for (const layerGroup of [undefined, "background", "walls", "areas", "measurements"]) {
  test(`a single selected ${layerGroup ?? "ungrouped"} layer exposes editing without double click`, () => {
    const elements = ["first", "second"].map(id => ({ id, type: "test.object", name: id, position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 }, props: {} }));
    const h = harness(390, { elements, elementTypesById: { "test.object": { name: "Object", layerGroup } } });
    const edit = () => h.find(node => node.props?.["aria-label"] === "core.ui.layers.edit");
    assert.equal(edit(), undefined);
    h.viewport().props.onSelectElements(["first"]);
    assert.ok(edit(), "A selected existing element needs a keyboard and touch editing action");
    edit().props.onClick();
    assert.equal(h.find(node => node.props?.title === "core.actions.edit: first").props.open, true);
    h.viewport().props.onSelectElements(["first", "second"]);
    assert.equal(edit(), undefined, "Do not imply a bulk editing action");
    h.viewport().props.onSelectElements([]);
    assert.equal(edit(), undefined);
  });
}


test("an editor contribution sees only the supported element in its owning composition", () => {
  const layer = type => ({ id: type, type, name: type, position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 }, props: {} });
  const elements = [layer("wall"), layer("other")], calls = [];
  const h = harness(1000, { elements, elementTypesById: { wall: { name: "Wall" }, other: { name: "Other" } },
    elementEditorPanels: [{ id: "review", elementType: "wall", render: target => { calls.push(target); return null; } }],
  });
  const open = id => { h.viewport().props.onSelectElements([id]); h.find(n => n.props?.["aria-label"] === "core.ui.layers.edit").props.onClick(); h.render(); };
  open("other");
  assert.equal(calls.length, 0);
  open("wall");
  assert.equal(calls.at(-1).compositionId, "room");
  assert.equal(calls.at(-1).element, elements[0]);
});

const editorTools = [
  { id: "camera", name: "Camera", quickAccess: "Camera", group: { id: "devices" }, prepare: async () => ({ resources: [] }) },
  { id: "room", name: "Rectangular room", quickAccess: "Room", group: { id: "structure" }, order: 10 },
  { id: "wall", name: "Wall", group: { id: "structure" }, order: 20 },
  { id: "rect", name: "Rectangle", group: { id: "structure" }, order: 30, variants: { id: "area", name: "Area" } },
  { id: "poly", name: "Polygon", group: { id: "structure" }, order: 40, variants: { id: "area", name: "Area" } },
  { id: "reference", name: "Reference", group: { id: "references" } },
];

test("the tool grid puts structure and devices first, preserves separate area tools and leaves the canvas unchanged", () => {
  const h = harness(1366, { editorTools });
  const visible = () => nodes(h.panel()).filter(node => node.type === "button").map(node => node.key);
  assert.deepEqual(visible(), ["core.navigate", "core.select", "core.measure_line", "room", "wall", null, "camera", "reference"]);
  h.find(node => node.key === "area").props.children[0].props.onClick();
  assert.deepEqual(visible().slice(6, 8), ["rect", "poly"]);
  h.find(node => node.key === "poly").props.onClick();
  assert.equal(h.find(node => node.key === "rect"), undefined);
  assert.equal(h.find(node => node.key === "area").props.children[0].props["aria-pressed"], true);
  assert.equal(h.viewport().props.elements.length, 0);
});

test("collapsed controls keep quick actions and ignore canvas shortcuts while choosing a resource or configuring it", async () => {
  const settings = [];
  const h = harness(390, { editorTools, onOpenToolSettings: async (...args) => settings.push(args) });
  const shortcuts = () => nodes(h.find(node => node.props?.className === "editorShortcuts")).filter(node => node.type === "button");
  assert.deepEqual(shortcuts().map(node => node.props["aria-label"]), ["Room", "Camera"]);
  shortcuts()[0].props.onClick();
  shortcuts()[1].props.onClick();
  const picker = () => h.find(node => node.props?.tool?.id === "camera");
  assert.equal(h.viewport().props.enableKeyboardShortcuts, false);
  picker().props.onCancel();
  assert.equal(h.viewport().props.enableKeyboardShortcuts, true);
  assert.equal(shortcuts()[0].props["aria-pressed"], true);
  shortcuts()[1].props.onClick();
  await picker().props.onConfigure("settings", { section: "add" });
  assert.equal(settings[0][0], "settings");
  assert.deepEqual({ ...settings[0][1] }, { section: "add", return_tool_id: "camera", return_composition_id: "room" });
  h.props.editorActive = false;
  assert.equal(h.viewport().props.enableKeyboardShortcuts, false);
  assert.equal(picker(), undefined);
  h.props.editorActive = true;
  picker().props.onChoose({ id: "chosen", label: "West", hint: "Place West" }, true);
  const hint = () => h.find(node => node.props?.className === "editorPlacementHint");
  assert.equal(hint().props.children[0].props.children, "Place West");
  assert.equal(h.viewport().props.elements.length, 0);
  hint().props.children[1].props.onClick();
  assert.equal(picker().props.requireChoice, true);
  picker().props.onCancel();
  hint().props.children[2].props.onClick();
  assert.equal(hint(), undefined);
  assert.equal(h.viewport().props.interactionMode, "navigate");
});
