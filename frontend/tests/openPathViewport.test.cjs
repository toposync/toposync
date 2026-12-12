const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");

const compile = (filename) => ts.transpileModule(fs.readFileSync(path.join(__dirname, "../src/ui", filename), "utf8"), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
}).outputText;
const viewportSource = compile("Viewport2D.tsx");
const navigation = { exports: {} };
vm.runInNewContext(compile("viewportNavigation.ts"), navigation);

function mount(vertices, { open = true, selected = false, limit = 256, editing = true, session = null } = {}) {
  const id = "drawing";
  const points = vertices.map(([x, z]) => ({ x, z }));
  const element = {
    id, name: id, type: id,
    position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 }, props: { vertices: points },
  };
  const calls = [], effects = [], listeners = {}, frames = [];
  const graphics = new Proxy({ measureText: () => ({ width: 1 }) }, {
    get: (target, name) => target[name] ?? ((...args) => calls.push([name, ...args])),
  });
  const canvas = {
    clientWidth: 800, clientHeight: 600, style: {},
    getContext: () => graphics, getBoundingClientRect: () => ({ left: 0, top: 0 }),
    setPointerCapture() {}, focus() {}, addEventListener(name, handler) { listeners[name] = handler; },
  };
  const context = {
    exports: {}, requestAnimationFrame(fn) { frames.push(fn); return frames.length; },
    ResizeObserver: class { observe() {} },
    document: { documentElement: { dataset: {} } },
    window: { addEventListener(name, handler) { listeners[name] = handler; } },
    getComputedStyle: () => ({ getPropertyValue: () => "" }),
    require(name) {
      if (name === "react") return { useRef: current => ({ current }), useEffect: callback => effects.push(callback) };
      if (name === "react/jsx-runtime") return { jsx: (_tag, props) => props };
      if (name === "./viewportNavigation") return navigation.exports;
      if (name.endsWith("/i18n")) return { i18n: { useI18n: () => ({ locale: "en", t: key => key }) } };
      return {};
    },
  };
  vm.runInNewContext(viewportSource, context);
  let selection = selected ? [id] : [], renderArgs, undoCount = 0, deletes = 0;
  const result = context.exports.Viewport2D({
    elements: [element], elementTypesById: { [id]: {
      layerGroup: open ? "lines" : "areas", ...(open && { editorPath: "open", maxEditorVertices: limit }),
      render2D: args => { renderArgs = args; },
    } },
    interactionMode: "select", toolSnapToGrid: false, initialCenter: { x: 0, z: 0 }, initialScale: 50,
    activeToolSession: session, selectedElementIds: selection, onSelectElements: ids => { selection = Array.from(ids); },
    onUndo: () => { undoCount++; }, removeElement: () => { deletes++; },
    updateElement: editing ? (_id, patch) => {
      Object.assign(element.position, patch.position);
      Object.assign(element.props, patch.props);
    } : undefined,
  });
  result.ref.current = canvas;
  effects.forEach(callback => callback());
  const draw = () => { while (frames.length) frames.shift()(0); };
  draw();
  function pointer(event, x, z) {
    listeners[event]({ clientX: 400 + x * 50, clientY: 300 + z * 50, button: 0,
      pointerId: 1, preventDefault() {} });
    draw();
  }
  return {
    pointer, calls, element, selection: () => selection, renderArgs: () => renderArgs,
    undoCount: () => undoCount, deletes: () => deletes,
    key(key, extra = {}) {
      listeners.keydown({ key, preventDefault() { this.defaultPrevented = true; }, ...extra });
      draw();
    },
    click(x, z) { pointer("pointerdown", x, z); pointer("pointerup", x, z); },
    drag(x, z, endX, endZ) {
      pointer("pointerdown", x, z); pointer("pointermove", endX, endZ); pointer("pointerup", endX, endZ);
    },
  };
}

test("open paths hit their authored edges only, including marquee selection", () => {
  const vertices = [[-3, -3], [3, -3], [3, 3]];
  const drawing = mount(vertices);
  drawing.click(0, 0);
  assert.deepEqual(drawing.selection(), []);
  drawing.drag(0.5, 0, 1, 0.5);
  assert.deepEqual(drawing.selection(), []);
  drawing.drag(2.8, 0, 3.3, 0.5);
  assert.deepEqual(drawing.selection(), ["drawing"]);
  assert.equal(drawing.renderArgs().selected, true);
  assert.equal(drawing.calls.some(([name]) => name === "closePath"), false);

  const area = mount(vertices, { open: false });
  area.click(1, 0);
  assert.deepEqual(area.selection(), ["drawing"]);
  assert.equal(area.calls.some(([name]) => name === "closePath"), true);
});

test("two-point paths move, rotate, and expose a midpoint with a vertex limit", () => {
  const vertices = [[-2, 0], [2, 0]];
  const drawing = mount(vertices, { selected: true });
  drawing.key("ArrowRight");
  assert.deepEqual(Array.from(drawing.element.props.vertices, p => p.x), [-1.9, 2.1]);
  drawing.key("e");
  assert.ok(drawing.element.props.vertices[0].z < -0.5);
  assert.ok(drawing.element.props.vertices[1].z > 0.5);

  const insert = mount(vertices, { selected: true });
  insert.drag(0, 0, 0, 1);
  assert.deepEqual(Array.from(insert.element.props.vertices, p => [p.x, p.z]), [[-2, 0], [0, 1], [2, 0]]);
  insert.drag(-2, 0, -2, -1);
  assert.equal(insert.element.props.vertices[0].z, -1);

  const limited = mount(vertices, { selected: true, limit: 2 });
  limited.drag(0, 0, 0, 1);
  assert.equal(limited.element.props.vertices.length, 2);
});

test("editor-only drawing distinguishes editing from read-only replicas", () => {
  const vertices = [[0, 0], [1, 0]];
  assert.equal(mount(vertices).renderArgs().editing, true);
  assert.equal(mount(vertices, { editing: false }).renderArgs().editing, false);
});

test("an active tool can undo its draft before host undo or deletion", () => {
  const intercepted = [];
  const drawing = mount([[0, 0], [2, 0]], { selected: true, session: {
    onKeyDown(event) { intercepted.push(event.key); event.preventDefault(); },
  } });
  drawing.key("Backspace");
  drawing.key("z", { ctrlKey: true });
  assert.deepEqual(intercepted, ["Backspace", "z"]);
  assert.equal(drawing.deletes(), 0);
  assert.equal(drawing.undoCount(), 0);
});
