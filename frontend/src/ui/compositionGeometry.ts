import type { BoundsXZ, CompositionElement, CompositionElementPatch, ElementType, PlanePoint } from "@toposync/plugin-api";

/** Resolve only a unique local area. A missing extension must leave the full view available. */
export function resolveInitialViewArea(
  id: unknown, elements: CompositionElement[], definitions: Record<string, ElementType>,
): { element: CompositionElement; bounds: BoundsXZ } | undefined {
  if (typeof id !== "string" || !id.trim()) return;
  const matches = elements.filter(element => element.id === id);
  if (matches.length !== 1) return;
  const element = matches[0];
  const definition = definitions[element.type];
  if (definition?.layerGroup !== "areas" || !definition.getMain2DBounds) return;
  try {
    if (definition.editorPath === "polygon" && !validGeometry(element, definition.editorPath)) return;
    const bounds = definition.getMain2DBounds(element);
    if (!bounds) return;
    const { minX, maxX, minZ, maxZ } = bounds;
    if (![minX, maxX, minZ, maxZ, maxX - minX, maxZ - minZ].every(Number.isFinite) ||
        maxX <= minX || maxZ <= minZ) return;
    return { element, bounds };
  } catch {
    return;
  }
}

type PathKind = ElementType["editorPath"];

function isPoint(value: unknown): value is PlanePoint {
  return !!value && typeof value === "object" && !Array.isArray(value) &&
    "x" in value && "z" in value && Number.isFinite(value.x) && Number.isFinite(value.z);
}

export function pathPoints(element: CompositionElement, kind: PathKind): PlanePoint[] {
  if (!kind) return [];
  const { a, b, vertices } = element.props;
  const points = kind === "segment" ? [a, b] : vertices;
  if (!Array.isArray(points) || points.length < (kind === "polygon" ? 3 : 2)) return [];
  if (!points.every(isPoint)) return [];
  return points;
}

export function polygonArea(vertices: PlanePoint[]): number {
  if (vertices.length < 3) return 0;
  let sum = 0;
  for (let i = 0; i < vertices.length; i++) {
    const a = vertices[i];
    const b = vertices[(i + 1) % vertices.length];
    sum += a.x * b.z - b.x * a.z;
  }
  return Math.abs(sum) / 2;
}

function validGeometry(element: CompositionElement, kind: PathKind) {
  if (![element.position, element.rotation].every(vector => isPoint(vector) && Number.isFinite(vector.y))) return false;
  if (!kind) return true;
  const points = pathPoints(element, kind);
  if (!points.length) return false;
  for (let index = 0; index < points.length; index++) {
    if (index === 0 && kind !== "polygon") continue;
    const previous = points[(index || points.length) - 1];
    const current = points[index];
    if (Math.hypot(previous.x - current.x, previous.z - current.z) <= 1e-6) return false;
  }
  return kind !== "polygon" || polygonArea(points) > 1e-9;
}

export function transformPath(
  element: CompositionElement, kind: PathKind, transform: (point: PlanePoint) => PlanePoint,
): CompositionElementPatch {
  const position = transform({ x: element.position.x, z: element.position.z });
  if (!kind) return { position };
  const vertices = pathPoints(element, kind).map(point => ({ ...point, ...transform(point) }));
  return { position, props: kind === "segment" ? { a: vertices[0], b: vertices[1] } : { vertices } };
}

export type ElementEdit = { source: CompositionElement; patch: CompositionElementPatch; result: CompositionElement };

export function prepareEdits(
  elements: CompositionElement[], definitions: Record<string, ElementType>,
  change: (element: CompositionElement, definition: ElementType | undefined) => CompositionElementPatch,
): ElementEdit[] | null {
  const edits: ElementEdit[] = [];
  for (const source of elements) {
    const definition = definitions[source.type];
    if (!validGeometry(source, definition?.editorPath)) return null;
    const patch = change(source, definition);
    if (!patch || patch.id !== undefined || patch.type !== undefined) return null;
    const result = mergeElement(source, patch);
    if (!validGeometry(result, definition?.editorPath)) return null;
    edits.push({ source, patch, result });
  }
  return edits;
}

export function mergeElement(el: CompositionElement, patch: CompositionElementPatch): CompositionElement {
  return {
    ...el,
    ...patch,
    position: { ...el.position, ...patch.position },
    rotation: { ...el.rotation, ...patch.rotation },
    props: { ...el.props, ...patch.props },
  };
}
