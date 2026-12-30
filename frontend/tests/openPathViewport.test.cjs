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

const geometry = { exports: {} }, historyModule = { exports: {} };
vm.runInNewContext(compile("compositionGeometry.ts"), geometry);
vm.runInNewContext(compile("compositionHistory.ts"), historyModule);

function mount(vertices, { open = true, selected = false, limit = 256, editing = true, session = null,
  editorPath = open ? "open" : "polygon", definition = {}, props = {}, others = [] } = {}) {
  const id = "drawing";
  const points = vertices.map(([x, z, fields]) => ({ x, z, ...fields }));
  const element = {
    id, name: id, type: id,
    position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 }, props: { vertices: points, ...props },
  };
  const elements = [element, ...others];
  const history = new historyModule.exports.CompositionHistory();
  const snapshot = () => ({ id: "room", elements: structuredClone(elements) });
  let error = false, updates = 0;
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
    exports: {}, structuredClone, requestAnimationFrame(fn) { frames.push(fn); return frames.length; },
    ResizeObserver: class { observe() {} },
    document: { documentElement: { dataset: {} } },
    window: { addEventListener(name, handler) { listeners[name] = handler; } },
    getComputedStyle: () => ({ getPropertyValue: () => "" }),
    require(name) {
      if (name === "react") return { default: { useLayoutEffect: callback => effects.push(callback) }, useRef: current => ({ current }), useEffect: callback => effects.push(callback) };
      if (name === "react/jsx-runtime") return { jsx: (_tag, props) => props };
      if (name === "./compositionGeometry") return geometry.exports;
      if (name === "./viewportNavigation") return navigation.exports;
      if (name.endsWith("/i18n")) return { i18n: { useI18n: () => ({ locale: "en", t: key => key }) } };
      return {};
    },
  };
  vm.runInNewContext(viewportSource, context);
  let selection = selected ? elements.map(item => item.id) : [], renderArgs, undoCount = 0, deletes = 0;
  const result = context.exports.Viewport2D({
    elements, elementTypesById: { [id]: {
      layerGroup: "third-party", editorPath, maxEditorVertices: limit, ...definition,
      render2D: args => { renderArgs = args; },
    } },
    interactionMode: "select", toolSnapToGrid: false, initialCenter: { x: 0, z: 0 }, initialScale: 50,
    activeToolSession: session, selectedElementIds: selection, onSelectElements: ids => { selection = Array.from(ids); },
    onGeometryError: invalid => { error = invalid; },
    onBeginUndoGroup: history.begin, onEndUndoGroup: history.end,
    onUndo: () => {
      undoCount++;
      history.move("undo", snapshot())?.elements.forEach((item, index) => Object.assign(elements[index], item));
    },
    removeElement: () => { deletes++; },
    updateElement: editing ? (target, patch) => {
      updates++;
      history.record(snapshot());
      const item = elements.find(candidate => candidate.id === target);
      Object.assign(item, geometry.exports.mergeElement(item, patch));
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
    error: () => error, updates: () => updates, pointer, calls, element, selection: () => selection, renderArgs: () => renderArgs,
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

const authored = [[-2, 0, { y: 3, meta: { tag: "north" } }], [2, 0, { y: 5 }], [0, 2, { label: "C" }]];

test("undeclared fields do not become editable shapes or affect selection", () => {
  const drawing = mount(authored, { selected: true, editorPath: null,
    props: { a: { x: 8, z: 1 }, b: { x: 7, z: 1 } } });
  const before = structuredClone(drawing.element.props);
  drawing.key("ArrowRight");
  drawing.key("q");
  assert.equal(drawing.element.position.x, 0.1);
  assert.ok(drawing.element.rotation.y > 0);
  assert.deepEqual(structuredClone(drawing.element.props), before);
  drawing.click(1, 0.5);
  assert.deepEqual(drawing.selection(), []);
});

for (const [type, editorPath] of [["Boundary", "open"], ["Pool", "polygon"], ["Area", "polygon"], ["Wall", "segment"]]) {
  test(type + " declares a path and keeps attributes through transforms, handles and undo", () => {
    const source = fs.readFileSync(path.join(__dirname, "../../extensions/structural/ui/src/elements", type + "ElementType.tsx"), "utf8");
    assert.ok(source.includes('editorPath: "' + editorPath + '"'));
    const drawing = mount(authored, { selected: true, editorPath,
      props: { a: { x: -2, z: 0, y: 3, meta: { tag: "north" } }, b: { x: 2, z: 0, y: 5 } } });
    const point = () => editorPath === "segment" ? drawing.element.props.a : drawing.element.props.vertices[0];
    const original = structuredClone(drawing.element);
    drawing.key("ArrowRight");
    assert.equal(point().x, -1.9);
    drawing.key("e");
    assert.ok(point().z < -0.5);
    assert.equal(point().y, 3);
    assert.equal(point().meta.tag, "north");
    drawing.key("z", { ctrlKey: true });
    drawing.key("z", { ctrlKey: true });
    assert.deepEqual(structuredClone(drawing.element), original);
    drawing.pointer("pointerdown", -2, 0);
    drawing.pointer("pointermove", -3, -1);
    assert.equal(drawing.updates(), 2);
    assert.equal(drawing.renderArgs().element === drawing.element, false);
    drawing.pointer("pointercancel", -3, -1);
    assert.deepEqual(structuredClone(drawing.element), original);
    drawing.drag(-2, 0, -3, -1);
    assert.equal(point().x, -3);
    assert.equal(point().meta.tag, "north");
    assert.equal(point().y, 3);
    drawing.key("z", { ctrlKey: true });
    assert.deepEqual(structuredClone(drawing.element), original);
    drawing.drag(-2, 0, 2, 0);
    assert.equal(drawing.error(), true);
    assert.deepEqual(structuredClone(drawing.element), original);
    drawing.key("ArrowUp");
    assert.equal(drawing.error(), false);
  });
}

test("mixed selection previews a translation, cancels and commits as one undo", () => {
  const other = { id: "second", type: "custom", position: { x: 3, y: 9, z: 3 },
    rotation: { x: 0, y: 0, z: 0 }, props: { vertices: ["opaque"] } };
  const drawing = mount(authored, { selected: true, others: [other] });
  drawing.pointer("pointerdown", -1, 0);
  drawing.pointer("pointermove", 0, 1);
  assert.equal(drawing.renderArgs().elements[1].position.x, 4);
  drawing.key("Escape");
  drawing.pointer("pointerup", 0, 1);
  assert.equal(drawing.updates(), 0);
  drawing.drag(-1, 0, 0, 1);
  assert.equal(other.position.x, 4);
  assert.equal(other.position.y, 9);
  assert.equal(drawing.element.props.vertices[0].x, -1);
  assert.equal(drawing.element.props.vertices[0].y, 3);
  drawing.key("z", { ctrlKey: true });
  assert.equal(other.position.x, 3);
  assert.equal(drawing.element.props.vertices[0].x, -2);
  drawing.key("q");
  assert.equal(drawing.element.props.vertices[0].meta.tag, "north");
  assert.deepEqual(other.props.vertices, ["opaque"]);
});

test("bad geometry and failing adapters refuse the entire selection without side effects", () => {
  const other = { id: "second", type: "custom", position: { x: 3, y: 9, z: 3 },
    rotation: { x: 0, y: 0, z: 0 }, props: {} };
  const drawing = mount(authored, { selected: true, others: [other], definition: {
    translate2D({ element }) { element.props.vertices[0].y = 0; throw Error("invalid"); },
    rotate2D() { return { position: { x: Infinity } }; },
  } });
  drawing.key("ArrowRight");
  drawing.key("e");
  assert.equal(drawing.error(), true);
  assert.equal(drawing.updates(), 0);
  assert.equal(drawing.element.props.vertices[0].y, 3);
  const bad = mount([...authored, [1, NaN]], { selected: true });
  bad.key("ArrowRight");
  assert.equal(bad.error(), true);
  assert.equal(bad.updates(), 0);
});

test("initial view follows a unique local area and ignores unavailable or invalid geometry", () => {
  const area = { id: "room", type: "shape", props: { extent: 4 } };
  const shape = { layerGroup: "areas", getMain2DBounds: element =>
    ({ minX: 0, minZ: -1, maxX: element.props.extent, maxZ: 1 }) };
  const resolve = (id, items = [area], definition = shape) =>
    geometry.exports.resolveInitialViewArea(id, items, { shape: definition });
  assert.equal(resolve("room").bounds.maxX, 4);
  area.props.extent = 6;
  assert.equal(resolve("room").bounds.maxX, 6);
  for (const id of [null, {}, "", "other"]) assert.equal(resolve(id), undefined);
  assert.equal(resolve("room", [area, { ...area }]), undefined);
  assert.equal(resolve("room", [area], { ...shape, layerGroup: "walls" }), undefined);
  assert.equal(resolve("room", [area], {}), undefined);
  assert.equal(resolve("room", [area], { ...shape, getMain2DBounds() { throw new Error("unavailable"); } }), undefined);
  const polygon = { ...shape, editorPath: "polygon" };
  const origin = { x: 0, y: 0, z: 0 };
  const vertices = [{ x: 0, z: 0 }, { x: 2, z: 2 }, { x: 4, z: 4 }];
  const room = { ...area, position: origin, rotation: origin, props: { ...area.props, vertices } };
  // A diagonal has nonzero extents along both axes, but encloses no area.
  assert.equal(resolve("room", [room], polygon), undefined);
  vertices[1].z = 3;
  assert.equal(resolve("room", [room], polygon).element, room);
  for (const extent of [0, -1, Infinity, NaN]) {
    area.props.extent = extent;
    assert.equal(resolve("room"), undefined);
  }
});
