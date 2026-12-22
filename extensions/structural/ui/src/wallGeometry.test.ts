declare const require: any;

import type {
  CompositionElement,
  EditorToolContext,
  EditorToolPointerEvent,
  EditorToolSession,
  PlanePoint,
  Viewport2DContext,
} from "@toposync/plugin-api";

import {
  AREA_ELEMENT_TYPE_ID,
  AREA_POLYGON_TOOL_ID,
  AREA_SQUARE_WITH_WALLS_TOOL_ID,
  BOUNDARY_TOOL_ID,
  BOUNDARY_ELEMENT_TYPE_ID,
  MAX_BOUNDARY_VERTICES,
  WALL_GATE_TOOL_ID,
  DEFAULT_WALL_COLOR,
  DEFAULT_WALL_WIDTH,
  WALL_ELEMENT_TYPE_ID,
  WALL_TOOL_ID,
} from "./constants";
import { distanceToPath, readBoundaryVertices } from "./boundaryGeometry";
import { openingDistanceForInput, parseOpeningDistance, readWallOpenings, resolveWallOpenings, openingsToProps } from "./wallOpenings";
import { distanceBetweenPoints } from "./geometry";
import { parsePhysicalHeightInput, readPhysicalHeightMeters } from "./wallPhysicalHeight";
import {
  formatMeters,
  formatSquareMeters,
  polygonAreaSquareMeters,
  polygonMeasurementAnchor,
} from "./measurementOverlay";
import { createStructuralTools } from "./tools/structuralTools";
import {
  buildWallFootprints,
  buildWallIntervalFootprint,
  editorWallGeometry,
  getWallFootprint,
  buildWallTopology,
  findNearestWallNode,
  snapVerticesToTopology,
  snapAreaVerticesToWallNodes,
} from "./wallGeometry";

const test: (name: string, fn: () => void | Promise<void>) => void =
  require("node:test").test;
const assert: any = require("node:assert/strict");

test("opening measurements accept complete localized decimals within the authored wall", () => {
  const min = 2.3000000000000003 / 2, max = 11.5 - min;
  assert.equal(parseOpeningDistance("10,2", min, max), 10.2);
  assert.equal(parseOpeningDistance("10.2", min, max), 10.2);
  assert.equal(parseOpeningDistance("1,15", min, max), min);
  assert.equal(parseOpeningDistance("10,35", min, max), max);
  for (const invalid of ["", "1", "10.36", "1,2,3", "5m", "Infinity"]) {
    assert.equal(parseOpeningDistance(invalid, min, max), null);
  }
});

test("opening inputs omit binary tails while unrelated edits keep the measured coordinates", () => {
  const center = 5.550000000000001;
  const width = 2.3000000000000003;
  const [gate] = readWallOpenings([{ id: "gate", kind: "door", passage_kind: "gate", center_m: center, width_m: width }]);
  assert.equal(openingDistanceForInput(gate.center_m), 5.55);
  assert.equal(openingDistanceForInput(gate.width_m), 2.3);
  assert.equal(openingDistanceForInput(5.550123456789), 5.550123456789);
  const [saved] = openingsToProps([{ ...gate, name: "Side gate" }]);
  assert.equal(saved.center_m, center);
  assert.equal(saved.width_m, width);
});

test("physical height stays unknown for old walls without modifying their properties", () => {
  const props = { width: 0.15, color: "#fff" };
  const before = JSON.stringify(props);
  assert.equal(readPhysicalHeightMeters((props as Record<string, unknown>).physical_height_meters), null);
  assert.equal(JSON.stringify(props), before);
  for (const invalid of [null, undefined, "2.7", true, 0, -1, NaN, Infinity]) {
    assert.equal(readPhysicalHeightMeters(invalid), null);
  }
});

test("measured wall height accepts decimal metres and persists as number, not visual height", () => {
  for (const input of ["2.45", "2,45", " 2.45 "]) {
    const parsed = parsePhysicalHeightInput(input);
    assert.deepEqual(parsed, { valid: true, value: 2.45 });
    if (!parsed.valid) throw new Error("Expected physical measurement");
    const restored = JSON.parse(JSON.stringify({ props: { width: .15, physical_height_meters: parsed.value } }));
    assert.equal(readPhysicalHeightMeters(restored.props.physical_height_meters), 2.45);
    assert.equal(restored.props.width, .15);
  }
  assert.deepEqual(parsePhysicalHeightInput(""), { valid: true, value: null });
  assert.deepEqual(parsePhysicalHeightInput("   "), { valid: true, value: null });
  const cleared = JSON.parse(JSON.stringify({ physical_height_meters: null }));
  assert.equal(readPhysicalHeightMeters(cleared.physical_height_meters), null);
});

test("invalid physical heights are rejected rather than clamped or silently made unknown", () => {
  for (const input of ["0", "-2", "NaN", "Infinity", "2 metres", "0x10", "2,4.5", "1e309", "9".repeat(400)]) {
    assert.deepEqual(parsePhysicalHeightInput(input), { valid: false });
  }
  assert.deepEqual(parsePhysicalHeightInput("0.001"), { valid: true, value: .001 });
});

function wall(
  id: string,
  a: PlanePoint,
  b: PlanePoint,
  width = DEFAULT_WALL_WIDTH,
): CompositionElement {
  return {
    id,
    type: WALL_ELEMENT_TYPE_ID,
    name: id,
    position: { x: (a.x + b.x) / 2, y: 0, z: (a.z + b.z) / 2 },
    rotation: { x: 0, y: 0, z: 0 },
    props: { a, b, width, color: DEFAULT_WALL_COLOR, openings: [] },
  };
}

function pointer(
  kind: EditorToolPointerEvent["kind"],
  rawWorld: PlanePoint,
  options: Partial<EditorToolPointerEvent> = {},
): EditorToolPointerEvent {
  return {
    kind,
    world: options.world ?? rawWorld,
    rawWorld,
    screen: options.screen ?? { x: rawWorld.x * 100, y: rawWorld.z * 100 },
    button: options.button ?? 0,
    buttons: options.buttons ?? 1,
    pointerType: options.pointerType ?? "mouse",
    shiftKey: options.shiftKey ?? false,
    altKey: options.altKey ?? false,
    metaKey: options.metaKey ?? false,
    ctrlKey: options.ctrlKey ?? false,
  };
}

function assertClose(actual: number, expected: number, epsilon = 1e-6): void {
  assert.ok(
    Math.abs(actual - expected) <= epsilon,
    `expected ${actual} to be within ${epsilon} of ${expected}`,
  );
}

function assertPointClose(
  actual: PlanePoint,
  expected: PlanePoint,
  epsilon = 1e-6,
): void {
  assertClose(actual.x, expected.x, epsilon);
  assertClose(actual.z, expected.z, epsilon);
}

function allFinite(points: PlanePoint[]): boolean {
  return points.every(
    (point) => Number.isFinite(point.x) && Number.isFinite(point.z),
  );
}

function must<T>(value: T | null | undefined): T {
  if (value == null) throw new Error("expected value to be present");
  return value;
}

function createFakeCanvasContext(): CanvasRenderingContext2D & {
  texts: string[];
} {
  const texts: string[] = [];
  const context: Partial<CanvasRenderingContext2D> & { texts: string[] } = {
    texts,
    save: () => undefined,
    restore: () => undefined,
    setLineDash: () => undefined,
    beginPath: () => undefined,
    moveTo: () => undefined,
    lineTo: () => undefined,
    closePath: () => undefined,
    stroke: () => undefined,
    fill: () => undefined,
    fillRect: () => undefined,
    strokeRect: () => undefined,
    arc: () => undefined,
    measureText: (text) =>
      ({ width: String(text).length * 7 }) as TextMetrics,
    fillText: (text) => {
      texts.push(String(text));
    },
  };
  return context as CanvasRenderingContext2D & { texts: string[] };
}

function createFakeViewport(scale = 100): Viewport2DContext {
  return {
    canvas: {} as HTMLCanvasElement,
    width: 640,
    height: 480,
    dpr: 1,
    scale,
    worldToScreen: (point) => ({
      x: 120 + point.x * scale,
      y: 120 + point.z * scale,
    }),
    screenToWorld: (point) => ({
      x: (point.x - 120) / scale,
      z: (point.y - 120) / scale,
    }),
  };
}

test("measurement helpers format lengths and polygon areas", () => {
  const i18n = { getLocale: () => "en" as const };
  assert.equal(formatMeters(1.234, i18n), "1.23 m");
  assert.equal(formatSquareMeters(6, i18n), "6.00 m²");

  const rectangle = [
    { x: 0, z: 0 },
    { x: 2, z: 0 },
    { x: 2, z: 3 },
    { x: 0, z: 3 },
  ];
  assert.equal(polygonAreaSquareMeters(rectangle), 6);
  assert.equal(polygonAreaSquareMeters([...rectangle].reverse()), 6);
  assert.equal(
    polygonAreaSquareMeters([
      { x: 0, z: 0 },
      { x: 2, z: 0 },
      { x: 2, z: 2 },
    ]),
    2,
  );
  assert.equal(polygonAreaSquareMeters(rectangle.slice(0, 2)), 0);
  assertPointClose(polygonMeasurementAnchor(rectangle), { x: 1, z: 1.5 });
});

test("L-shaped 90 degree walls share the same joined corner points", () => {
  const footprints = buildWallFootprints([
    wall("horizontal", { x: 0, z: 0 }, { x: 1, z: 0 }),
    wall("vertical", { x: 1, z: 0 }, { x: 1, z: 1 }),
  ]);

  const horizontal = must(footprints.get("horizontal"));
  const vertical = must(footprints.get("vertical"));
  assertPointClose(horizontal.endLeft, vertical.startLeft);
  assertPointClose(horizontal.endRight, vertical.startRight);
});

test("acute angle falls back to local bevel cap when the miter would exceed the limit", () => {
  const angle = (10 * Math.PI) / 180;
  const footprints = buildWallFootprints([
    wall("base", { x: -1, z: 0 }, { x: 0, z: 0 }),
    wall("acute", { x: 0, z: 0 }, { x: -Math.cos(angle), z: Math.sin(angle) }),
  ]);

  const base = must(footprints.get("base"));
  assertPointClose(base.endLeft, { x: 0, z: DEFAULT_WALL_WIDTH / 2 });
  assertPointClose(base.endRight, { x: 0, z: -DEFAULT_WALL_WIDTH / 2 });
});

test("obtuse angle keeps a finite miter instead of falling back to the straight cap", () => {
  const angle = (45 * Math.PI) / 180;
  const footprints = buildWallFootprints([
    wall("base", { x: -1, z: 0 }, { x: 0, z: 0 }),
    wall("obtuse", { x: 0, z: 0 }, { x: Math.cos(angle), z: Math.sin(angle) }),
  ]);

  const base = must(footprints.get("base"));
  const obtuse = must(footprints.get("obtuse"));
  assertPointClose(base.endLeft, obtuse.startLeft);
  assertPointClose(base.endRight, obtuse.startRight);
  assert.ok(
    base.endLeft.x < -0.005,
    "expected obtuse miter to move away from the straight cap",
  );
  assert.ok(
    distanceBetweenPoints(base.endLeft, { x: 0, z: 0 }) <=
      DEFAULT_WALL_WIDTH + 1e-6,
  );
});

test("colinear connected walls close on the same cap edge", () => {
  const footprints = buildWallFootprints([
    wall("left", { x: 0, z: 0 }, { x: 1, z: 0 }),
    wall("right", { x: 1, z: 0 }, { x: 2, z: 0 }),
  ]);

  const left = must(footprints.get("left"));
  const right = must(footprints.get("right"));
  assertPointClose(left.endLeft, right.startLeft);
  assertPointClose(left.endRight, right.startRight);
});

test("near endpoints join only inside the width-based tolerance", () => {
  const inside = buildWallFootprints([
    wall("a", { x: 0, z: 0 }, { x: 1, z: 0 }),
    wall("b", { x: 1.05, z: 0 }, { x: 2.05, z: 0 }),
  ]);
  const outside = buildWallFootprints([
    wall("a", { x: 0, z: 0 }, { x: 1, z: 0 }),
    wall("b", { x: 1.07, z: 0 }, { x: 2.07, z: 0 }),
  ]);

  assertClose(inside.get("a")?.endLeft.x ?? NaN, 1.025);
  assertClose(inside.get("b")?.startLeft.x ?? NaN, 1.025);
  assertClose(outside.get("a")?.endLeft.x ?? NaN, 1);
  assertClose(outside.get("b")?.startLeft.x ?? NaN, 1.07);
});

test("opening interval near but not touching an endpoint keeps the opening cut straight", () => {
  const footprints = buildWallFootprints([
    wall("horizontal", { x: 0, z: 0 }, { x: 1, z: 0 }),
    wall("vertical", { x: 1, z: 0 }, { x: 1, z: 1 }),
  ]);
  const horizontal = must(footprints.get("horizontal"));

  const nearEnd = must(buildWallIntervalFootprint(horizontal, 0.95, 1));
  assertClose(nearEnd.points[0].x, 0.95);
  assertClose(nearEnd.points[3].x, 0.95);
  assertPointClose(nearEnd.points[1], horizontal.endLeft);
  assertPointClose(nearEnd.points[2], horizontal.endRight);
});

test("degree three junction uses local caps and keeps finite coordinates", () => {
  const footprints = buildWallFootprints([
    wall("west", { x: -1, z: 0 }, { x: 0, z: 0 }),
    wall("east", { x: 0, z: 0 }, { x: 1, z: 0 }),
    wall("north", { x: 0, z: 0 }, { x: 0, z: 1 }),
  ]);

  assert.equal(footprints.size, 3);
  for (const footprint of footprints.values()) {
    assert.ok(allFinite(footprint.polygon));
    assert.equal(
      footprint.startNode.refs.length === 3 ||
        footprint.endNode.refs.length === 3,
      true,
    );
  }
});

test("area vertices render snapped to nearby wall nodes without changing distant vertices", () => {
  const elements = [
    wall("base", { x: 0, z: 0 }, { x: 1, z: 0 }),
    wall("north", { x: 1, z: 0 }, { x: 1, z: 1 }),
  ];

  const snapped = snapAreaVerticesToWallNodes(elements, [
    { x: 1.04, z: 0.02 },
    { x: 1, z: 1 },
    { x: 0.9, z: 1.2 },
  ]);

  assertPointClose(snapped[0], { x: 1, z: 0 });
  assertPointClose(snapped[1], { x: 1, z: 1 });
  assertPointClose(snapped[2], { x: 0.9, z: 1.2 });
});

test("area render snap follows a moved wall endpoint while persisted area vertices stay unchanged", () => {
  const movedWall = wall("base", { x: 0, z: 0 }, { x: 1.02, z: 0.01 });
  const persistedVertices = [{ x: 1, z: 0 }];

  const snapped = snapAreaVerticesToWallNodes([movedWall], persistedVertices);

  assert.deepEqual(persistedVertices[0], { x: 1, z: 0 });
  assertPointClose(snapped[0], { x: 1.02, z: 0.01 });
});

test("area vertex snap remains finite for degree three wall nodes", () => {
  const elements = [
    wall("west", { x: -1, z: 0 }, { x: 0, z: 0 }),
    wall("east", { x: 0, z: 0 }, { x: 1, z: 0 }),
    wall("north", { x: 0, z: 0 }, { x: 0, z: 1 }),
  ];

  const snapped = snapAreaVerticesToWallNodes(elements, [{ x: 0.02, z: 0.02 }]);

  assert.ok(allFinite(snapped));
  assertPointClose(snapped[0], { x: 0, z: 0 });
});

function createToolHarness(
  toolId: string,
  initialElements: CompositionElement[] = [],
): { elements: CompositionElement[]; session: EditorToolSession } {
  const elements: CompositionElement[] = [...initialElements];
  let nextElementId = 1;
  const tool = must(
    createStructuralTools({} as any).find(
      (candidate) => candidate.id === toolId,
    ),
  );

  const context: EditorToolContext = {
    i18n: {} as any,
    getElements: () => elements,
    createElement: (typeId, init) => {
      const element: CompositionElement = {
        id: `created-${nextElementId}`,
        type: typeId,
        name: init?.name ?? "",
        position: {
          x: init?.position?.x ?? 0,
          y: init?.position?.y ?? 0,
          z: init?.position?.z ?? 0,
        },
        rotation: {
          x: init?.rotation?.x ?? 0,
          y: init?.rotation?.y ?? 0,
          z: init?.rotation?.z ?? 0,
        },
        props: init?.props ?? {},
      };
      nextElementId += 1;
      elements.push(element);
      return element.id;
    },
    updateElement: (id, patch) => {
      const element = elements.find(item => item.id === id);
      if (element && patch.props) Object.assign(element.props, patch.props);
    },
    removeElement: () => undefined,
    openEditor: () => undefined,
    closeEditor: () => undefined,
  };

  return { elements, session: tool.createSession(context) };
}

function createWallToolHarness(): {
  elements: CompositionElement[];
  session: EditorToolSession;
} {
  return createToolHarness(WALL_TOOL_ID);
}

test("wall tool snaps a new wall start to an existing wall endpoint", () => {
  const { elements, session } = createWallToolHarness();

  session.onPointerEvent?.(pointer("down", { x: 0, z: 0 }, { altKey: true }));
  session.onPointerEvent?.(
    pointer("down", { x: 1.03, z: 0.02 }, { altKey: true }),
  );
  assert.equal(elements.length, 1);

  const firstEnd = elements[0].props.b as PlanePoint;
  session.onPointerEvent?.(
    pointer(
      "down",
      { x: 1.055, z: 0.04 },
      { world: { x: 1.1, z: 0 }, altKey: false },
    ),
  );
  session.onPointerEvent?.(
    pointer(
      "down",
      { x: 1.03, z: 1.02 },
      { world: { x: 1, z: 1 }, altKey: false },
    ),
  );

  assert.equal(elements.length, 2);
  assert.deepEqual(elements[1].props.a, firstEnd);
});

test("wall tool Alt bypasses endpoint and grid snap", () => {
  const { elements, session } = createWallToolHarness();

  session.onPointerEvent?.(pointer("down", { x: 0, z: 0 }, { altKey: true }));
  session.onPointerEvent?.(
    pointer("down", { x: 1.03, z: 0.02 }, { altKey: true }),
  );
  assert.equal(elements.length, 1);

  const rawStart = { x: 1.055, z: 0.04 };
  session.onPointerEvent?.(
    pointer("down", rawStart, { world: rawStart, altKey: true }),
  );
  session.onPointerEvent?.(
    pointer(
      "down",
      { x: 1.03, z: 1.02 },
      { world: { x: 1.03, z: 1.02 }, altKey: true },
    ),
  );

  assert.equal(elements.length, 2);
  assert.deepEqual(elements[1].props.a, rawStart);
  assert.notDeepEqual(elements[1].props.a, elements[0].props.b);
});

test("wall tool preview draws live length measurement", () => {
  const { session } = createWallToolHarness();
  const canvasContext = createFakeCanvasContext();

  session.onPointerEvent?.(pointer("down", { x: 0, z: 0 }, { altKey: true }));
  session.onPointerEvent?.(
    pointer("move", { x: 1.23, z: 0 }, { altKey: true, buttons: 1 }),
  );
  session.renderOverlay2D?.({
    ctx: canvasContext,
    viewport: createFakeViewport(),
  });

  assert.ok(canvasContext.texts.includes("1.23 m"));
});

test("rectangular area tool preview draws area and side measurements", () => {
  const { session } = createToolHarness(AREA_SQUARE_WITH_WALLS_TOOL_ID);
  const canvasContext = createFakeCanvasContext();

  session.onPointerEvent?.(pointer("down", { x: 0, z: 0 }));
  session.onPointerEvent?.(pointer("move", { x: 2, z: 3 }, { buttons: 1 }));
  session.renderOverlay2D?.({
    ctx: canvasContext,
    viewport: createFakeViewport(),
  });

  assert.ok(canvasContext.texts.includes("6.00 m²"));
  assert.equal(
    canvasContext.texts.filter((text) => text === "2.00 m").length,
    2,
  );
  assert.equal(
    canvasContext.texts.filter((text) => text === "3.00 m").length,
    2,
  );
});

test("rectangular room tool creates an area and walls with exactly matching vertices", () => {
  const { elements, session } = createToolHarness(
    AREA_SQUARE_WITH_WALLS_TOOL_ID,
  );

  session.onPointerEvent?.(pointer("down", { x: 0, z: 0 }));
  session.onPointerEvent?.(pointer("down", { x: 2, z: 1 }));

  const area = must(
    elements.find((element) => element.type === AREA_ELEMENT_TYPE_ID),
  );
  const walls = elements.filter(
    (element) => element.type === WALL_ELEMENT_TYPE_ID,
  );
  const vertices = area.props.vertices as PlanePoint[];

  assert.equal(walls.length, 4);
  for (let index = 0; index < walls.length; index += 1) {
    assert.deepEqual(walls[index].props.a, vertices[index]);
    assert.deepEqual(
      walls[index].props.b,
      vertices[(index + 1) % vertices.length],
    );
  }
});

test("area polygon tool snaps authored vertices to existing wall nodes", () => {
  const existingWall = wall("existing", { x: 0, z: 0 }, { x: 1, z: 0 });
  const { elements, session } = createToolHarness(AREA_POLYGON_TOOL_ID, [
    existingWall,
  ]);

  session.onPointerEvent?.(
    pointer("down", { x: 1.03, z: 0.01 }, { world: { x: 1, z: 0 } }),
  );
  session.onPointerEvent?.(pointer("down", { x: 1, z: 1 }));
  session.onPointerEvent?.(pointer("down", { x: 0, z: 1 }));
  session.onPointerEvent?.(pointer("dblclick", { x: 0, z: 1 }));

  const area = must(
    elements.find((element) => element.type === AREA_ELEMENT_TYPE_ID),
  );
  const vertices = area.props.vertices as PlanePoint[];

  assert.deepEqual(vertices[0], existingWall.props.b);
});


test("virtual boundaries preserve an open path, can finish with two points, and allow undo and cancellation", () => {
  const { session, elements } = createToolHarness(BOUNDARY_TOOL_ID);
  const down = (x: number, z: number) => session.onPointerEvent?.(pointer("down", { x, z }));
  const key = (value: string) => session.onKeyDown?.({ key: value, preventDefault() {} } as KeyboardEvent);
  down(0, 0);
  down(3, 0);
  key("Escape");
  assert.equal(elements.length, 0);
  down(1, 2);
  down(3, 2);
  down(3, 2);
  down(4, 5);
  key("Backspace");
  key("Enter");
  assert.equal(elements.length, 1);
  assert.equal(elements[0].type, BOUNDARY_ELEMENT_TYPE_ID);
  assert.deepEqual(elements[0].props.vertices, [{ x: 1, z: 2 }, { x: 3, z: 2 }]);
  down(0, 0);
  down(1, 0);
  down(1, 1);
  session.onPointerEvent?.(pointer("dblclick", { x: 1, z: 1 }));
  const vertices = readBoundaryVertices(elements[1].props.vertices);
  assert.equal(vertices.length, 3);
  assert.equal(distanceToPath({ x: 0.5, z: 0.5 }, vertices), 0.5);
  assert.equal(distanceToPath({ x: 1, z: 0.5 }, vertices), 0);
  assert.deepEqual(readBoundaryVertices([{ x: 0, z: 0 }, { x: 0, z: 0 }, { x: 1, z: 1 }]), [{ x: 0, z: 0 }, { x: 1, z: 1 }]);
  assert.deepEqual(readBoundaryVertices([{ x: 0, z: 0 }, { x: NaN, z: 8 }]), []);
  assert.deepEqual(readBoundaryVertices(Array(MAX_BOUNDARY_VERTICES + 1).fill({ x: 0, z: 0 })), []);
});

test("gate tool uses a door-compatible subtype and preserves existing passage metadata", () => {
  const existing = wall("front-wall", { x: 0, z: 0 }, { x: 10, z: 0 });
  existing.props.openings = [{ id: "old-gate", kind: "door", passage_kind: "gate", center_m: 1, width_m: 1, name: "Old gate", drawing_tolerance_m: 0 }];
  const { session } = createToolHarness(WALL_GATE_TOOL_ID, [existing]);
  session.onPointerEvent?.(pointer("down", { x: 7, z: 0 }));
  session.onPointerEvent?.(pointer("up", { x: 7, z: 0 }));
  const openings = readWallOpenings(existing.props.openings);
  assert.equal(openings.length, 2);
  assert.equal(openings[1].kind, "door");
  assert.equal(openings[1].passage_kind, "gate");
  assert.equal(openings[1].width_m, 3);
  assert.equal(openings[0].name, "Old gate");
  assert.equal(openings[0].drawing_tolerance_m, 0);
});

test("structural editor resolves the same passage intervals and boundary segments as the camera service fixture", () => {
  const fixture = require("../../../../tests/fixtures/structural_crossings.json");
  const [physical, virtual] = fixture.composition.elements;
  const openings = readWallOpenings(physical.props.openings);
  const resolved = resolveWallOpenings(openings, distanceBetweenPoints(physical.props.a, physical.props.b), 3.2);
  assert.deepEqual(resolved.filter(o => o.kind === "door").map(o => [o.start_m, o.end_m]), fixture.expected.wall_permitted_intervals_m);
  assert.deepEqual(openingsToProps(openings), physical.props.openings);
  const vertices = readBoundaryVertices(virtual.props.vertices);
  assert.deepEqual(vertices.slice(1).map((end, i) => [vertices[i], end]), fixture.expected.boundary_segments);
});

test("editor areas and walls share one draw but never reuse joins after moving a wall", () => {
  const walls = [
    wall("a", { x: 0, z: 0 }, { x: 3, z: 0 }),
    wall("b", { x: 3, z: 0 }, { x: 3, z: 2 }),
  ];
  const viewport = createFakeViewport();
  const first = editorWallGeometry(viewport, walls);
  assert.equal(editorWallGeometry(viewport, walls), first);
  assert.deepEqual(first.footprints, buildWallFootprints(walls));
  const points = [{ x: 3.01, z: 0.01 }];
  assert.deepEqual(snapVerticesToTopology(first.topology, points), [{ x: 3, z: 0 }]);
  walls[0] = wall("a", { x: 0, z: 0 }, { x: 4, z: 0 });
  walls[1] = wall("b", { x: 4, z: 0 }, { x: 4, z: 2 });
  const next = editorWallGeometry(createFakeViewport(), walls);
  assert.deepEqual(next.footprints, buildWallFootprints(walls));
  assert.deepEqual(snapVerticesToTopology(next.topology, points), points);
  assert.notEqual(editorWallGeometry(viewport, []), first);
});

test("individual queries, snapping and drawing reuse one topology per scene revision", () => {
  const geometry = require("./geometry");
  const original = geometry.distanceBetweenPoints;
  for (const size of [25, 50, 100]) {
    const walls = Array.from({ length: size }, (_, i) =>
      wall(String(i), { x: i, z: 0 }, { x: i, z: 3 }));
    const reference = buildWallFootprints(walls.slice());
    let distances = 0;
    geometry.distanceBetweenPoints = (a: PlanePoint, b: PlanePoint) => {
      distances++;
      return original(a, b);
    };
    try {
      const start = performance.now();
      const actual = walls.map(item => getWallFootprint(item, walls));
      const queryMillis = performance.now() - start;
      assert.deepEqual(actual, Array.from(reference.values()));
      assert.equal(distances, size + 2 * size * (size - 1));
      const beforeDraw = distances;
      const drawStart = performance.now();
      const viewport = createFakeViewport();
      for (const item of walls) editorWallGeometry(viewport, walls).footprints.get(item.id);
      const lookupMillis = performance.now() - drawStart;
      assert.equal(buildWallTopology(walls), editorWallGeometry(viewport, walls).topology);
      assert.equal(distances, beforeDraw);
      assert.ok(findNearestWallNode(walls, { x: 0, z: 0 }));
      assert.equal(distances, beforeDraw + size * 2);
      console.log({ size, topologyDistances: beforeDraw, queryMillis, lookupMillis });
    } finally {
      geometry.distanceBetweenPoints = original;
    }
  }
});

test("preview, removed neighbour and undo keep independent mitres", () => {
  const fixed = wall("a", { x: 0, z: 0 }, { x: 3, z: 0 });
  const neighbour = wall("b", { x: 3, z: 0 }, { x: 3, z: 2 });
  const confirmed = [fixed, neighbour];
  const corner = getWallFootprint(fixed, confirmed);
  const preview = wall("b", { x: 4, z: 0 }, { x: 4, z: 2 });
  assert.deepEqual(getWallFootprint(preview, confirmed), buildWallFootprints([fixed, preview]).get("b"));
  const solo = getWallFootprint(fixed, [fixed]);
  assert.notDeepEqual(solo, corner);
  assert.deepEqual(getWallFootprint(fixed, [fixed, preview]), solo);
  assert.equal(getWallFootprint(fixed, confirmed), corner);
});
