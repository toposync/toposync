import React, { useEffect, useRef } from "react";

import type {
  CompositionElement,
  CompositionElementPatch,
  EditorFileDropEvent,
  EditorToolPointerEvent,
  EditorToolSession,
  ElementType,
  PlanePoint,
  Vector2,
  Viewport2DContext,
} from "@toposync/plugin-api";

import { i18n } from "../util/i18n";
import { computeMain2DBounds, padBounds } from "./main2d/shared";
import { DEFAULT_THEME_ID } from "../util/theme";
import { panNavigation, rotateNavigationDelta, wheelNavigationScale, zoomNavigation } from "./viewportNavigation";

type Props = {
  elements: CompositionElement[];
  elementTypesById: Record<string, ElementType>;
  activeToolSession?: EditorToolSession | null;
  interactionMode?: "navigate" | "select";
  enableKeyboardShortcuts?: boolean;
  toolSnapToGrid?: boolean;
  hiddenElementIds?: string[];
  lockedElementIds?: string[];
  selectedElementIds?: string[];
  onSelectElements?: (elementIds: string[]) => void;
  onOpenEditor?: (elementId: string) => void;
  updateElement?: (elementId: string, patch: CompositionElementPatch) => void;
  removeElement?: (elementId: string) => void;
  duplicateElements?: (elements: CompositionElement[]) => string[];
  onDropFiles?: (event: EditorFileDropEvent) => void;
  onBeginUndoGroup?: () => void;
  onEndUndoGroup?: () => void;
  onUndo?: () => void;
  onRedo?: () => void;
  initialFit?: "content";
  /** Optional camera-centered starting view, used by focused editor replicas. */
  initialCenter?: PlanePoint;
  initialScale?: number;
  /** Initial visible span in metres on the shorter viewport axis; takes precedence over initialScale. */
  initialSpan?: number;
  minScale?: number;
  maxScale?: number;
  displayRotationDegrees?: 0 | 90 | 180 | 270;
};

function toVector2(x: number, y: number): Vector2 {
  return { x, y };
}

function toPlanePoint(x: number, z: number): PlanePoint {
  return { x, z };
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return Boolean(v) && typeof v === "object" && !Array.isArray(v);
}

function readNumber(v: unknown, fallback: number): number {
  return typeof v === "number" && Number.isFinite(v) ? v : fallback;
}

function readPlanePoint(v: unknown): PlanePoint | null {
  if (!isRecord(v)) return null;
  const x = v.x;
  const z = v.z;
  if (typeof x !== "number" || typeof z !== "number") return null;
  if (!Number.isFinite(x) || !Number.isFinite(z)) return null;
  return { x, z };
}

function readVertices(v: unknown): PlanePoint[] {
  if (!Array.isArray(v)) return [];
  const out: PlanePoint[] = [];
  for (const item of v) {
    const p = readPlanePoint(item);
    if (p) out.push(p);
  }
  return out;
}

function clamp(v: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, v));
}

function normalizeDisplayRotationDegrees(value: number | undefined): 0 | 90 | 180 | 270 {
  return value === 90 || value === 180 || value === 270 ? value : 0;
}

function worldDeltaToScreen(dx: number, dz: number, rotation: number): Vector2 {
  return rotateNavigationDelta({ x: dx, y: dz }, rotation);
}

function screenDeltaToWorld(dx: number, dy: number, rotation: number): PlanePoint {
  const delta = rotateNavigationDelta({ x: dx, y: dy }, -rotation);
  return toPlanePoint(delta.x, delta.y);
}

const SNAP_STEP = 0.1; // meters
const WALL_ENDPOINT_SNAP_MIN_METERS = 0.08;
const WALL_ENDPOINT_SNAP_SCREEN_PX = 12;

function snapScalar(v: number, step: number): number {
  const inv = 1 / step;
  return Math.round(v * inv) / inv;
}

function snapPoint(p: PlanePoint, step: number): PlanePoint {
  return { x: snapScalar(p.x, step), z: snapScalar(p.z, step) };
}

function dot(a: PlanePoint, b: PlanePoint): number {
  return a.x * b.x + a.z * b.z;
}

function sub(a: PlanePoint, b: PlanePoint): PlanePoint {
  return { x: a.x - b.x, z: a.z - b.z };
}

function add(a: PlanePoint, b: PlanePoint): PlanePoint {
  return { x: a.x + b.x, z: a.z + b.z };
}

function mul(v: PlanePoint, s: number): PlanePoint {
  return { x: v.x * s, z: v.z * s };
}

function rotateAround(p: PlanePoint, center: PlanePoint, angleRad: number): PlanePoint {
  const dx = p.x - center.x;
  const dz = p.z - center.z;
  const c = Math.cos(angleRad);
  const s = Math.sin(angleRad);
  return { x: center.x + dx * c - dz * s, z: center.z + dx * s + dz * c };
}

function distPointToSegment(p: PlanePoint, a: PlanePoint, b: PlanePoint): number {
  const ab = sub(b, a);
  const ap = sub(p, a);
  const denom = dot(ab, ab);
  if (denom <= 1e-9) return Math.hypot(ap.x, ap.z);
  const t = clamp(dot(ap, ab) / denom, 0, 1);
  const q = add(a, mul(ab, t));
  return Math.hypot(p.x - q.x, p.z - q.z);
}

function segmentIntersectsRect(
  start: Vector2, end: Vector2, left: number, right: number, top: number, bottom: number,
): boolean {
  let enter = 0;
  let exit = 1;
  for (const [origin, delta, minimum, maximum] of [
    [start.x, end.x - start.x, left, right],
    [start.y, end.y - start.y, top, bottom],
  ]) {
    if (delta === 0) {
      if (origin < minimum || origin > maximum) return false;
      continue;
    }
    const a = (minimum - origin) / delta;
    const b = (maximum - origin) / delta;
    enter = Math.max(enter, Math.min(a, b));
    exit = Math.min(exit, Math.max(a, b));
    if (enter > exit) return false;
  }
  return true;
}

function pointInPolygon(p: PlanePoint, vertices: PlanePoint[]): boolean {
  let inside = false;
  for (let i = 0, j = vertices.length - 1; i < vertices.length; j = i++) {
    const xi = vertices[i].x;
    const zi = vertices[i].z;
    const xj = vertices[j].x;
    const zj = vertices[j].z;

    const intersects =
      zi > p.z !== zj > p.z && p.x < ((xj - xi) * (p.z - zi)) / (zj - zi + 1e-12) + xi;
    if (intersects) inside = !inside;
  }
  return inside;
}

function polygonArea(vertices: PlanePoint[]): number {
  if (vertices.length < 3) return 0;
  let sum = 0;
  for (let i = 0; i < vertices.length; i++) {
    const a = vertices[i];
    const b = vertices[(i + 1) % vertices.length];
    sum += a.x * b.z - b.x * a.z;
  }
  return Math.abs(sum) / 2;
}

function averageVertex(vertices: PlanePoint[]): PlanePoint {
  const total = vertices.reduce(add, { x: 0, z: 0 });
  return { x: total.x / vertices.length, z: total.z / vertices.length };
}

function polygonCentroid(vertices: PlanePoint[]): PlanePoint {
  if (vertices.length === 0) return { x: 0, z: 0 };
  if (vertices.length < 3) {
    return averageVertex(vertices);
  }

  let area2 = 0;
  let cx = 0;
  let cz = 0;
  for (let i = 0; i < vertices.length; i++) {
    const a = vertices[i];
    const b = vertices[(i + 1) % vertices.length];
    const cross = a.x * b.z - b.x * a.z;
    area2 += cross;
    cx += (a.x + b.x) * cross;
    cz += (a.z + b.z) * cross;
  }

  if (Math.abs(area2) < 1e-9) {
    return averageVertex(vertices);
  }

  const denom = 3 * area2;
  return { x: cx / denom, z: cz / denom };
}

function midpoint(a: PlanePoint, b: PlanePoint): PlanePoint {
  return { x: (a.x + b.x) / 2, z: (a.z + b.z) / 2 };
}

function roundRectPath(ctx: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, r: number) {
  const anyCtx = ctx as unknown as { roundRect?: (x: number, y: number, w: number, h: number, r: number) => void };
  if (typeof anyCtx.roundRect === "function") {
    anyCtx.roundRect(x, y, w, h, r);
    return;
  }

  const radius = Math.max(0, Math.min(r, Math.min(w, h) / 2));
  ctx.moveTo(x + radius, y);
  ctx.lineTo(x + w - radius, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + radius);
  ctx.lineTo(x + w, y + h - radius);
  ctx.quadraticCurveTo(x + w, y + h, x + w - radius, y + h);
  ctx.lineTo(x + radius, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - radius);
  ctx.lineTo(x, y + radius);
  ctx.quadraticCurveTo(x, y, x + radius, y);
}

type RGB = { r: number; g: number; b: number };

function cssVar(styles: CSSStyleDeclaration, name: string, fallback: string): string {
  const value = styles.getPropertyValue(name).trim();
  return value || fallback;
}

function parseRgb(value: string): RGB | null {
  const hex = value.trim();
  const shortMatch = /^#([0-9a-fA-F]{3})$/.exec(hex);
  if (shortMatch) {
    const [r, g, b] = shortMatch[1].split("");
    return {
      r: Number.parseInt(r + r, 16),
      g: Number.parseInt(g + g, 16),
      b: Number.parseInt(b + b, 16),
    };
  }
  const longMatch = /^#([0-9a-fA-F]{6})$/.exec(hex);
  if (longMatch) {
    const n = longMatch[1];
    return {
      r: Number.parseInt(n.slice(0, 2), 16),
      g: Number.parseInt(n.slice(2, 4), 16),
      b: Number.parseInt(n.slice(4, 6), 16),
    };
  }
  const rgbMatch = /^rgba?\(([^)]+)\)$/.exec(hex);
  if (rgbMatch) {
    const parts = rgbMatch[1]
      .split(",")
      .map((part) => Number.parseFloat(part.trim()))
      .filter((part) => Number.isFinite(part));
    if (parts.length >= 3) {
      return {
        r: Math.max(0, Math.min(255, parts[0])),
        g: Math.max(0, Math.min(255, parts[1])),
        b: Math.max(0, Math.min(255, parts[2])),
      };
    }
  }
  return null;
}

function rgba(rgb: RGB | null, alpha: number, fallback: string): string {
  if (!rgb) return fallback;
  return `rgba(${rgb.r},${rgb.g},${rgb.b},${alpha})`;
}

type Camera2D = { cx: number; cz: number; scale: number };

type ResolvedViewport2DStyles = {
  themeId: string;
  fontFamilySans: string;
  textPrimary: string;
  textMuted: string;
  borderStrong: string;
  surfaceSolid: string;
  canvasBg: string;
  gridMinor: string;
  gridMajor: string;
  accentAxis: string;
  accentLabelBg: string;
  accentLabelText: string;
  markerFill: string;
  selectionPrimary: string;
  selectionSecondary: string;
  selectionShadow: string;
  selectionSoftFill: string;
  handleBase: string;
  handleGhost: string;
};

type VertexHandleHit =
  | { kind: "wall-endpoint"; endpoint: "a" | "b" }
  | { kind: "poly-vertex"; vertexIndex: number }
  | { kind: "poly-ghost"; edgeIndex: number };

type Interaction =
  | { kind: "none" }
  | { kind: "tool"; pointerId: number }
  | {
      kind: "select-box";
      pointerId: number;
      startScreen: Vector2;
      currentScreen: Vector2;
      additive: boolean;
      baseSelection: string[];
    }
  | {
      kind: "pan";
      pointerId: number;
      startScreen: Vector2;
      startCamera: Camera2D;
      startedByLeft: boolean;
      forwardClickToTool: boolean;
      moved: boolean;
    }
  | {
      kind: "drag";
      pointerId: number;
      startElements: CompositionElement[];
      targetIds: string[];
      startScreen: Vector2;
      startWorldSnapped: PlanePoint;
      moved: boolean;
      duplicateRequested: boolean;
      duplicated: boolean;
      toggleOffId: string | null;
      selectOnlyOnClickId: string | null;
    }
  | {
      kind: "rotate";
      pointerId: number;
      pivot: PlanePoint;
      startAngle: number;
      startElements: CompositionElement[];
      targetIds: string[];
      currentScreen: Vector2;
      snappedDelta: number;
      stepDeg: number;
      radiusPx: number;
    }
  | {
      kind: "wall-endpoint-drag";
      pointerId: number;
      elementId: string;
      startElement: CompositionElement;
      endpoint: "a" | "b";
      startA: PlanePoint;
      startB: PlanePoint;
    }
  | {
      kind: "poly-vertex-drag";
      pointerId: number;
      elementId: string;
      startElement: CompositionElement;
      vertexIndex: number;
      startVertices: PlanePoint[];
    }
  | {
      kind: "poly-ghost-drag";
      pointerId: number;
      elementId: string;
      startElement: CompositionElement;
      edgeIndex: number;
      startVertices: PlanePoint[];
      startScreen: Vector2;
      activated: boolean;
    };

export function Viewport2D({
  elements,
  elementTypesById,
  activeToolSession,
  interactionMode = "select",
  enableKeyboardShortcuts = true,
  toolSnapToGrid = true,
  hiddenElementIds,
  lockedElementIds,
  selectedElementIds,
  onSelectElements,
  onOpenEditor,
  updateElement,
  removeElement,
  duplicateElements,
  onDropFiles,
  onBeginUndoGroup,
  onEndUndoGroup,
  onUndo,
  onRedo,
  initialFit,
  initialCenter,
  initialScale,
  initialSpan,
  minScale = 18,
  maxScale = 240,
  displayRotationDegrees = 0,
}: Props): React.ReactElement {
  const { locale, t } = i18n.useI18n();

  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const drawRef = useRef<(() => void) | null>(null);

  const numberFmtRef = useRef<Intl.NumberFormat>(
    new Intl.NumberFormat(locale, { minimumFractionDigits: 2, maximumFractionDigits: 2 }),
  );

  const elementsRef = useRef<CompositionElement[]>(elements);
  const elementTypesRef = useRef<Record<string, ElementType>>(elementTypesById);
  const toolSessionRef = useRef<EditorToolSession | null>(activeToolSession ?? null);
  const interactionModeRef = useRef<"navigate" | "select">(interactionMode);
  const enableKeyboardShortcutsRef = useRef<boolean>(enableKeyboardShortcuts);
  const toolSnapToGridRef = useRef<boolean>(toolSnapToGrid);
  const initialFitRef = useRef<Props["initialFit"]>(initialFit);
  const initialCenterRef = useRef<PlanePoint | undefined>(initialCenter);
  const initialScaleRef = useRef<number | undefined>(initialScale);
  const initialSpanRef = useRef<number | undefined>(initialSpan);
  const minScaleRef = useRef(minScale);
  const maxScaleRef = useRef(maxScale);
  const displayRotationDegreesRef = useRef<0 | 90 | 180 | 270>(
    normalizeDisplayRotationDegrees(displayRotationDegrees),
  );

  const selectedRef = useRef<string[]>(selectedElementIds ?? []);
  const onSelectRef = useRef<Props["onSelectElements"]>(onSelectElements);
  const onOpenEditorRef = useRef<Props["onOpenEditor"]>(onOpenEditor);
  const updateElementRef = useRef<Props["updateElement"]>(updateElement);
  const removeElementRef = useRef<Props["removeElement"]>(removeElement);
  const duplicateElementsRef = useRef<Props["duplicateElements"]>(duplicateElements);
  const onDropFilesRef = useRef<Props["onDropFiles"]>(onDropFiles);
  const onBeginUndoGroupRef = useRef<Props["onBeginUndoGroup"]>(onBeginUndoGroup);
  const onEndUndoGroupRef = useRef<Props["onEndUndoGroup"]>(onEndUndoGroup);
  const onUndoRef = useRef<Props["onUndo"]>(onUndo);
  const onRedoRef = useRef<Props["onRedo"]>(onRedo);

  const cameraRef = useRef<Camera2D>({ cx: 0, cz: 0, scale: 52 });
  const initialFitAppliedRef = useRef(false);
  const interactionRef = useRef<Interaction>({ kind: "none" });
  const hoverRef = useRef<string | null>(null);
  const rotateHoverRef = useRef(false);
  const vertexHoverRef = useRef<VertexHandleHit | null>(null);
  const spacePressedRef = useRef(false);
  const hiddenElementIdsRef = useRef<Set<string>>(new Set());
  const lockedElementIdsRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    elementsRef.current = elements;
    const existing = new Set(elements.map((e) => e.id));
    const next = selectedRef.current.filter((id) => existing.has(id));
    if (next.length !== selectedRef.current.length) {
      selectedRef.current = next;
      onSelectRef.current?.(next);
    }
    drawRef.current?.();
  }, [elements]);

  useEffect(() => {
    elementTypesRef.current = elementTypesById;
    drawRef.current?.();
  }, [elementTypesById]);

  React.useLayoutEffect(() => {
    toolSessionRef.current = activeToolSession ?? null;
    drawRef.current?.();
  }, [activeToolSession]);

  useEffect(() => {
    interactionModeRef.current = interactionMode;
    drawRef.current?.();
  }, [interactionMode]);

  useEffect(() => {
    enableKeyboardShortcutsRef.current = enableKeyboardShortcuts;
  }, [enableKeyboardShortcuts]);

  useEffect(() => {
    toolSnapToGridRef.current = toolSnapToGrid;
  }, [toolSnapToGrid]);

  useEffect(() => {
    initialFitRef.current = initialFit;
    initialFitAppliedRef.current = false;
    drawRef.current?.();
  }, [initialFit]);

  useEffect(() => {
    initialCenterRef.current = initialCenter;
    initialScaleRef.current = initialScale;
    initialSpanRef.current = initialSpan;
    initialFitAppliedRef.current = false;
    drawRef.current?.();
  }, [initialCenter?.x, initialCenter?.z, initialScale, initialSpan]);

  useEffect(() => {
    minScaleRef.current = minScale;
    cameraRef.current.scale = clamp(cameraRef.current.scale, minScaleRef.current, maxScaleRef.current);
    drawRef.current?.();
  }, [minScale]);

  useEffect(() => {
    maxScaleRef.current = maxScale;
    cameraRef.current.scale = clamp(cameraRef.current.scale, minScaleRef.current, maxScaleRef.current);
    drawRef.current?.();
  }, [maxScale]);

  useEffect(() => {
    displayRotationDegreesRef.current = normalizeDisplayRotationDegrees(displayRotationDegrees);
    drawRef.current?.();
  }, [displayRotationDegrees]);

  useEffect(() => {
    hiddenElementIdsRef.current = new Set(hiddenElementIds ?? []);
    rotateHoverRef.current = false;
    vertexHoverRef.current = null;
    const hoverId = hoverRef.current;
    if (hoverId && hiddenElementIdsRef.current.has(hoverId)) hoverRef.current = null;
    drawRef.current?.();
  }, [hiddenElementIds]);

  useEffect(() => {
    lockedElementIdsRef.current = new Set(lockedElementIds ?? []);
    rotateHoverRef.current = false;
    vertexHoverRef.current = null;
    drawRef.current?.();
  }, [lockedElementIds]);

  useEffect(() => {
    selectedRef.current = selectedElementIds ?? [];
    rotateHoverRef.current = false;
    vertexHoverRef.current = null;
    drawRef.current?.();
  }, [selectedElementIds]);

  useEffect(() => {
    onSelectRef.current = onSelectElements;
  }, [onSelectElements]);

  useEffect(() => {
    duplicateElementsRef.current = duplicateElements;
  }, [duplicateElements]);

  useEffect(() => {
    onOpenEditorRef.current = onOpenEditor;
  }, [onOpenEditor]);

  useEffect(() => {
    onDropFilesRef.current = onDropFiles;
  }, [onDropFiles]);

  useEffect(() => {
    updateElementRef.current = updateElement;
  }, [updateElement]);

  useEffect(() => {
    removeElementRef.current = removeElement;
  }, [removeElement]);

  useEffect(() => {
    onBeginUndoGroupRef.current = onBeginUndoGroup;
  }, [onBeginUndoGroup]);

  useEffect(() => {
    onEndUndoGroupRef.current = onEndUndoGroup;
  }, [onEndUndoGroup]);

  useEffect(() => {
    onUndoRef.current = onUndo;
  }, [onUndo]);

  useEffect(() => {
    onRedoRef.current = onRedo;
  }, [onRedo]);

  useEffect(() => {
    numberFmtRef.current = new Intl.NumberFormat(locale, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    drawRef.current?.();
  }, [locale]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;

    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const canvasEl: HTMLCanvasElement = canvas;
    const ctx2d: CanvasRenderingContext2D = ctx;

	    let raf = 0;
	    let dragRaf = 0;
	    let pendingDragPatch: Array<{ id: string; patch: CompositionElementPatch }> | null = null;
	    let rotateRaf = 0;
	    let pendingRotatePatch: Array<{ id: string; patch: CompositionElementPatch }> | null = null;
	    let vertexRaf = 0;
	    let pendingVertexPatch: { id: string; patch: CompositionElementPatch } | null = null;

    function isOpenPath(element: CompositionElement): boolean {
      return elementTypesRef.current[element.type]?.editorPath === "open";
    }

    function editorVertices(element: CompositionElement): PlanePoint[] {
      const vertices = readVertices(element.props.vertices);
      return vertices.length >= (isOpenPath(element) ? 2 : 3) ? vertices : [];
    }

    function insertableEdgeCount(element: CompositionElement, vertexCount: number): number {
      const limit = elementTypesRef.current[element.type]?.maxEditorVertices;
      if (limit !== undefined && vertexCount >= limit) return 0;
      return isOpenPath(element) ? vertexCount - 1 : vertexCount;
    }

    function themeIdForStyles(): string {
      const el = document.documentElement;
      return el.dataset.toposyncBaseTheme || el.dataset.toposyncTheme || DEFAULT_THEME_ID;
    }

    function stylesSignature(): string {
      const d = document.documentElement.dataset;
      return [
        d.toposyncBaseTheme ?? "",
        d.toposyncTheme ?? "",
        d.toposyncTransparency ?? "",
        d.toposyncAccent ?? "",
        d.toposyncViewport3d ?? "",
      ].join("|");
    }

    function resolveViewportStyles(): ResolvedViewport2DStyles {
      const styles = getComputedStyle(document.documentElement);
      const themeId = themeIdForStyles();
      const isDay = themeId !== "topo-night";

      const accentBlue = parseRgb(cssVar(styles, "--color-accent-blue", "#3b82f6"));
      const accentTeal = parseRgb(cssVar(styles, "--color-accent-teal", "#0ea5a4"));

      const fontFamilySans = cssVar(styles, "--font-family-sans", "ui-sans-serif, system-ui");
      const textPrimary = cssVar(styles, "--color-text-primary", isDay ? "#101418" : "rgba(230,232,242,0.96)");
      const textMuted = cssVar(styles, "--color-text-muted", isDay ? "rgba(16,20,24,0.72)" : "rgba(230,232,242,0.72)");
      const borderStrong = cssVar(styles, "--color-border-strong", isDay ? "rgba(16,20,24,0.2)" : "rgba(255,255,255,0.18)");
      const surfaceSolid = cssVar(styles, "--color-surface-solid", isDay ? "#ffffff" : "rgba(16,20,28,1)");
      const canvasBg = cssVar(styles, "--color-canvas2d-background", isDay ? "#f4f1ea" : "#070a16");
      const gridMinor = cssVar(styles, "--color-canvas2d-grid-minor", isDay ? "rgba(16,20,24,0.06)" : "rgba(255,255,255,0.06)");
      const gridMajor = cssVar(styles, "--color-canvas2d-grid-major", isDay ? "rgba(16,20,24,0.1)" : "rgba(255,255,255,0.1)");

      const accentAxis = rgba(accentBlue, 0.2, "rgba(59,130,246,0.2)");
      const accentLabelBg = rgba(
        parseRgb(surfaceSolid),
        isDay ? 0.9 : 0.82,
        isDay ? "rgba(255,255,255,0.9)" : "rgba(8,12,26,0.82)",
      );
      const markerFill = rgba(accentTeal, 0.95, "rgba(14,165,164,0.95)");
      const selectionPrimary = rgba(accentBlue, 0.92, "rgba(59,130,246,0.92)");
      const selectionSecondary = rgba(accentBlue, 0.55, "rgba(59,130,246,0.55)");
      const selectionShadow = rgba(accentBlue, 0.35, "rgba(59,130,246,0.35)");
      const selectionSoftFill = rgba(accentBlue, 0.08, "rgba(59,130,246,0.08)");

      return {
        themeId,
        fontFamilySans,
        textPrimary,
        textMuted,
        borderStrong,
        surfaceSolid,
        canvasBg,
        gridMinor,
        gridMajor,
        accentAxis,
        accentLabelBg,
        accentLabelText: textPrimary,
        markerFill,
        selectionPrimary,
        selectionSecondary,
        selectionShadow,
        selectionSoftFill,
        handleBase: isDay ? "rgba(255,255,255,0.96)" : "rgba(8,12,26,0.92)",
        handleGhost: isDay ? "rgba(255,255,255,0.85)" : "rgba(8,12,26,0.72)",
      };
    }

    let resolvedViewportStylesSignature = stylesSignature();
    let resolvedViewportStyles = resolveViewportStyles();

    function requestDraw() {
      if (raf) return;
      raf = requestAnimationFrame(() => {
        raf = 0;
        draw();
      });
    }

    function flushDragPatch() {
      if (!pendingDragPatch) return;
      const hidden = hiddenElementIdsRef.current;
      const locked = lockedElementIdsRef.current;
      for (const item of pendingDragPatch) {
        if (hidden.has(item.id) || locked.has(item.id)) continue;
        updateElementRef.current?.(item.id, item.patch);
      }
      pendingDragPatch = null;
      requestDraw();
    }

	    function flushRotatePatch() {
	      if (!pendingRotatePatch) return;
	      const hidden = hiddenElementIdsRef.current;
	      const locked = lockedElementIdsRef.current;
	      for (const item of pendingRotatePatch) {
	        if (hidden.has(item.id) || locked.has(item.id)) continue;
	        updateElementRef.current?.(item.id, item.patch);
	      }
	      pendingRotatePatch = null;
	      requestDraw();
	    }

    function flushVertexPatch() {
      if (!pendingVertexPatch) return;
      const { id, patch } = pendingVertexPatch;
      const hidden = hiddenElementIdsRef.current;
      const locked = lockedElementIdsRef.current;
      if (!hidden.has(id) && !locked.has(id)) {
        updateElementRef.current?.(id, patch);
      }
      pendingVertexPatch = null;
      requestDraw();
    }

    drawRef.current = requestDraw;

    function applyInitialFitIfNeeded(width: number, height: number) {
      if (initialFitAppliedRef.current) return;
      if (width <= 0 || height <= 0) return;

      const initialCenter = initialCenterRef.current;
      if (initialCenter) {
        cameraRef.current = {
          cx: initialCenter.x,
          cz: initialCenter.z,
          scale: clamp(initialSpanRef.current && Number.isFinite(initialSpanRef.current) && initialSpanRef.current > 0
            ? Math.max(1, Math.min(width, height) - 32) / initialSpanRef.current
            : initialScaleRef.current ?? 32, minScaleRef.current, maxScaleRef.current),
        };
        initialFitAppliedRef.current = true;
        return;
      }

      if (initialFitRef.current !== "content") return;
      if (elementsRef.current.length === 0) return;

      const editingPoints = updateElementRef.current
        ? elementsRef.current.filter(isOpenPath).flatMap(editorVertices)
        : [];
      const bounds = padBounds(computeMain2DBounds(elementsRef.current, elementTypesRef.current, editingPoints), 0.08, 0.5);
      const spanX = Math.max(1e-6, bounds.maxX - bounds.minX);
      const spanZ = Math.max(1e-6, bounds.maxZ - bounds.minZ);
      const usableWidth = Math.max(1, width - 32);
      const usableHeight = Math.max(1, height - 32);
      const rotation = displayRotationDegreesRef.current;
      const rotatedQuarterTurn = rotation === 90 || rotation === 270;
      const fitMinScale = Math.min(4, minScaleRef.current);
      const scale = clamp(
        Math.min(
          (rotatedQuarterTurn ? usableHeight : usableWidth) / spanX,
          (rotatedQuarterTurn ? usableWidth : usableHeight) / spanZ,
        ),
        fitMinScale,
        maxScaleRef.current,
      );
      cameraRef.current = {
        cx: (bounds.minX + bounds.maxX) / 2,
        cz: (bounds.minZ + bounds.maxZ) / 2,
        scale,
      };
      initialFitAppliedRef.current = true;
    }

    function resize() {
      const dpr = window.devicePixelRatio || 1;
      const w = canvasEl.clientWidth;
      const h = canvasEl.clientHeight;
      canvasEl.width = Math.max(1, Math.floor(w * dpr));
      canvasEl.height = Math.max(1, Math.floor(h * dpr));
      ctx2d.setTransform(dpr, 0, 0, dpr, 0, 0);
      applyInitialFitIfNeeded(w, h);
      requestDraw();
    }

    function draw() {
      const w = canvasEl.clientWidth;
      const h = canvasEl.clientHeight;
      applyInitialFitIfNeeded(w, h);

      ctx2d.clearRect(0, 0, w, h);
      const signature = stylesSignature();
      if (signature !== resolvedViewportStylesSignature) {
        resolvedViewportStylesSignature = signature;
        resolvedViewportStyles = resolveViewportStyles();
      }

      const {
        fontFamilySans,
        textMuted,
        borderStrong,
        canvasBg,
        gridMinor,
        gridMajor,
        accentAxis,
        accentLabelBg,
        accentLabelText,
        markerFill,
        selectionPrimary,
        selectionSecondary,
        selectionShadow,
        selectionSoftFill,
        handleBase,
        handleGhost,
      } = resolvedViewportStyles;

      ctx2d.fillStyle = canvasBg;
      ctx2d.fillRect(0, 0, w, h);

      const originX = w / 2;
      const originY = h / 2;
      const camera = cameraRef.current;
      const scale = camera.scale;
      const cx = camera.cx;
      const cz = camera.cz;
      const rotation = displayRotationDegreesRef.current;

      function worldToScreen(p: PlanePoint): Vector2 {
        const delta = worldDeltaToScreen((p.x - cx) * scale, (p.z - cz) * scale, rotation);
        return toVector2(originX + delta.x, originY + delta.y);
      }

      function screenToWorld(p: Vector2): PlanePoint {
        const delta = screenDeltaToWorld(p.x - originX, p.y - originY, rotation);
        return toPlanePoint(delta.x / scale + cx, delta.z / scale + cz);
      }

      const viewport: Viewport2DContext = {
        canvas: canvasEl,
        width: w,
        height: h,
        dpr: window.devicePixelRatio || 1,
        worldToScreen,
        screenToWorld,
        centerOn,
        scale,
      };

      const visibleWorld = [
        screenToWorld(toVector2(0, 0)),
        screenToWorld(toVector2(w, 0)),
        screenToWorld(toVector2(w, h)),
        screenToWorld(toVector2(0, h)),
      ];
      const minX = Math.min(...visibleWorld.map((point) => point.x));
      const maxX = Math.max(...visibleWorld.map((point) => point.x));
      const minZ = Math.min(...visibleWorld.map((point) => point.z));
      const maxZ = Math.max(...visibleWorld.map((point) => point.z));

      const targetPx = 52;
      const raw = targetPx / Math.max(1e-6, scale);
      const exp = Math.floor(Math.log10(raw));
      const base = Math.pow(10, exp);
      const frac = raw / base;
      const niceFrac = frac <= 1 ? 1 : frac <= 2 ? 2 : frac <= 5 ? 5 : 10;
      const majorStep = niceFrac * base;

      function drawGrid(stepWorld: number, style: { stroke: string; width: number }) {
        const inv = 1 / stepWorld;
        const startX = Math.floor(minX * inv);
        const endX = Math.ceil(maxX * inv);
        const startZ = Math.floor(minZ * inv);
        const endZ = Math.ceil(maxZ * inv);

        ctx2d.strokeStyle = style.stroke;
        ctx2d.lineWidth = style.width;

        for (let ix = startX; ix <= endX; ix++) {
          const x = ix / inv;
          const start = worldToScreen(toPlanePoint(x, minZ));
          const end = worldToScreen(toPlanePoint(x, maxZ));
          ctx2d.beginPath();
          ctx2d.moveTo(start.x, start.y);
          ctx2d.lineTo(end.x, end.y);
          ctx2d.stroke();
        }

        for (let iz = startZ; iz <= endZ; iz++) {
          const z = iz / inv;
          const start = worldToScreen(toPlanePoint(minX, z));
          const end = worldToScreen(toPlanePoint(maxX, z));
          ctx2d.beginPath();
          ctx2d.moveTo(start.x, start.y);
          ctx2d.lineTo(end.x, end.y);
          ctx2d.stroke();
        }
      }

      const minorPx = SNAP_STEP * scale;
      if (minorPx >= 8) {
        drawGrid(SNAP_STEP, { stroke: gridMinor, width: 1 });
      }
      drawGrid(majorStep, { stroke: gridMajor, width: 1 });

      ctx2d.strokeStyle = accentAxis;
      ctx2d.lineWidth = 1.25;
      ctx2d.beginPath();
      const axisXStart = worldToScreen(toPlanePoint(0, minZ));
      const axisXEnd = worldToScreen(toPlanePoint(0, maxZ));
      ctx2d.moveTo(axisXStart.x, axisXStart.y);
      ctx2d.lineTo(axisXEnd.x, axisXEnd.y);
      ctx2d.stroke();
      ctx2d.beginPath();
      const axisZStart = worldToScreen(toPlanePoint(minX, 0));
      const axisZEnd = worldToScreen(toPlanePoint(maxX, 0));
      ctx2d.moveTo(axisZStart.x, axisZStart.y);
      ctx2d.lineTo(axisZEnd.x, axisZEnd.y);
      ctx2d.stroke();

      ctx2d.fillStyle = markerFill;
      ctx2d.strokeStyle = borderStrong;
      ctx2d.font = `12px ${fontFamilySans}`;

	      const elementRank = (el: CompositionElement): number => {
	        const group = elementTypesRef.current[el.type]?.layerGroup ?? "";
	        if (group === "background") {
	          const mode = el.props?.mode;
	          if (mode === "tracing") return 0.5;
	          return -1;
	        }
	        if (group === "areas") return 0;
	        if (group === "walls") return 1;
	        if (group === "measurements") return 3;
	        return 2;
	      };

      const ordered = elementsRef.current
        .map((el, idx) => ({ el, idx }))
        .sort((a, b) => elementRank(a.el) - elementRank(b.el) || a.idx - b.idx)
        .map((v) => v.el);

      const hidden = hiddenElementIdsRef.current;

      const selectedIds = selectedRef.current;
      const selectedSet = new Set(selectedIds);
      for (const el of ordered) {
        if (hidden.has(el.id)) continue;
        const def = elementTypesRef.current[el.type];
        if (def?.render2D) {
          try {
            def.render2D({
              ctx: ctx2d, element: el, elements: elementsRef.current, viewport,
              editing: Boolean(updateElementRef.current), selected: selectedSet.has(el.id),
            });
          } catch (err) {
            console.error(`[render2D:${el.type}]`, err);
          }
          continue;
        }

        const p = worldToScreen(toPlanePoint(el.position.x, el.position.z));
        ctx2d.beginPath();
        ctx2d.arc(p.x, p.y, 7, 0, Math.PI * 2);
        ctx2d.fill();
        ctx2d.stroke();

        ctx2d.fillStyle = textMuted;
        ctx2d.fillText(el.name || el.type, p.x + 10, p.y + 4);
        ctx2d.fillStyle = markerFill;
      }

      const primaryId = selectedIds.length === 1 && !hidden.has(selectedIds[0]) ? selectedIds[0] : null;
      const selectedById = selectedIds.length
        ? new Map(elementsRef.current.map((e) => [e.id, e] as const))
        : null;

      if (selectedById) {
        for (const id of selectedIds) {
          if (hidden.has(id)) continue;
          const el = selectedById.get(id);
          if (!el) continue;

          const isPrimary = primaryId === id;
          const verts = editorVertices(el);
          const a = readPlanePoint(el.props.a);
          const b = readPlanePoint(el.props.b);

          ctx2d.save();
          ctx2d.strokeStyle = isPrimary ? selectionPrimary : selectionSecondary;
          ctx2d.lineWidth = isPrimary ? 3 : 2;
          ctx2d.shadowColor = isPrimary ? selectionShadow : "rgba(0,0,0,0)";
          ctx2d.shadowBlur = isPrimary ? 10 : 0;

          if (verts.length) {
            const pts = verts.map((p) => worldToScreen(p));
            ctx2d.beginPath();
            ctx2d.moveTo(pts[0].x, pts[0].y);
            for (let i = 1; i < pts.length; i++) ctx2d.lineTo(pts[i].x, pts[i].y);
            if (!isOpenPath(el)) ctx2d.closePath();
            ctx2d.stroke();
          } else if (a && b) {
            const pa = worldToScreen(a);
            const pb = worldToScreen(b);
            ctx2d.beginPath();
            ctx2d.moveTo(pa.x, pa.y);
            ctx2d.lineTo(pb.x, pb.y);
            ctx2d.stroke();
          } else {
            const p = worldToScreen(toPlanePoint(el.position.x, el.position.z));
            ctx2d.beginPath();
            ctx2d.arc(p.x, p.y, 11, 0, Math.PI * 2);
            ctx2d.stroke();
          }
          ctx2d.restore();
        }

	        if (primaryId) {
	          const selectedEl = selectedById.get(primaryId) ?? null;
	          if (selectedEl) {
            const group = elementTypesRef.current[selectedEl.type]?.layerGroup ?? "";
            const verts = editorVertices(selectedEl);
            const a = readPlanePoint(selectedEl.props.a);
            const b = readPlanePoint(selectedEl.props.b);

            let label: string | null = null;
            let anchorWorld: PlanePoint | null = null;
            if (group === "walls" && a && b) {
              label = `${numberFmtRef.current.format(Math.hypot(a.x - b.x, a.z - b.z))} m`;
              anchorWorld = { x: (a.x + b.x) / 2, z: (a.z + b.z) / 2 };
            } else if (group === "areas" && verts.length >= 3) {
              label = `${numberFmtRef.current.format(polygonArea(verts))} m²`;
              anchorWorld = polygonCentroid(verts);
            }

            if (label && anchorWorld) {
              const anchor = worldToScreen(anchorWorld);
              const anchorX = anchor.x;
              const anchorY = anchor.y - 18;

              ctx2d.save();
              ctx2d.font = `12px ${fontFamilySans}`;
              ctx2d.textAlign = "center";
              ctx2d.textBaseline = "middle";

              const metrics = ctx2d.measureText(label);
              const padX = 10;
              const boxW = metrics.width + padX * 2;
              const boxH = 24;
              const x0 = anchorX - boxW / 2;
              const y0 = anchorY - boxH / 2;

              ctx2d.shadowColor = "rgba(0,0,0,0.30)";
              ctx2d.shadowBlur = 14;
              ctx2d.fillStyle = accentLabelBg;
              ctx2d.strokeStyle = borderStrong;
              ctx2d.lineWidth = 1;
              ctx2d.beginPath();
              roundRectPath(ctx2d, x0, y0, boxW, boxH, 999);
              ctx2d.fill();
              ctx2d.shadowBlur = 0;
              ctx2d.stroke();

              ctx2d.fillStyle = accentLabelText;
              ctx2d.fillText(label, anchorX, anchorY);
              ctx2d.restore();
            }

            const canEditVertices =
              !hidden.has(selectedEl.id) &&
              !lockedElementIdsRef.current.has(selectedEl.id) &&
              !toolSessionRef.current &&
              interactionModeRef.current === "select";

            if (canEditVertices) {
              const handleRadiusPx = 6;
              const ghostRadiusPx = 4;

              const vertexHover = vertexHoverRef.current;
              const interaction = interactionRef.current;
              const activeHandle: VertexHandleHit | null =
                interaction.kind === "wall-endpoint-drag" && interaction.elementId === selectedEl.id
                  ? { kind: "wall-endpoint", endpoint: interaction.endpoint }
                  : interaction.kind === "poly-vertex-drag" && interaction.elementId === selectedEl.id
                    ? { kind: "poly-vertex", vertexIndex: interaction.vertexIndex }
                    : interaction.kind === "poly-ghost-drag" && interaction.elementId === selectedEl.id
                      ? { kind: "poly-ghost", edgeIndex: interaction.edgeIndex }
                      : null;

              const isHandleHot = (handle: VertexHandleHit): boolean => {
                const match = (a: VertexHandleHit | null): boolean => {
                  if (!a) return false;
                  if (a.kind !== handle.kind) return false;
                  if (a.kind === "wall-endpoint") return a.endpoint === (handle as Extract<VertexHandleHit, { kind: "wall-endpoint" }>).endpoint;
                  if (a.kind === "poly-vertex") return a.vertexIndex === (handle as Extract<VertexHandleHit, { kind: "poly-vertex" }>).vertexIndex;
                  return a.edgeIndex === (handle as Extract<VertexHandleHit, { kind: "poly-ghost" }>).edgeIndex;
                };
                return match(activeHandle) || match(vertexHover);
              };

              const drawHandle = (pt: PlanePoint, handle: VertexHandleHit, opts: { ghost: boolean }) => {
                const p = worldToScreen(pt);
                const hot = isHandleHot(handle);
                ctx2d.save();
                ctx2d.shadowColor = hot && !opts.ghost ? selectionShadow : "rgba(0,0,0,0)";
                ctx2d.shadowBlur = hot && !opts.ghost ? 12 : 0;
                ctx2d.fillStyle = opts.ghost ? handleGhost : handleBase;
                ctx2d.strokeStyle = opts.ghost
                  ? hot
                    ? selectionPrimary
                    : selectionSecondary
                  : hot
                    ? selectionPrimary
                    : selectionSecondary;
                ctx2d.lineWidth = hot ? 2.5 : 2;
                if (opts.ghost) ctx2d.setLineDash([3, 3]);
                ctx2d.beginPath();
                ctx2d.arc(p.x, p.y, opts.ghost ? ghostRadiusPx : handleRadiusPx, 0, Math.PI * 2);
                ctx2d.fill();
                ctx2d.stroke();
                ctx2d.restore();
              };

              if (group === "walls" && a && b) {
                drawHandle(a, { kind: "wall-endpoint", endpoint: "a" }, { ghost: false });
                drawHandle(b, { kind: "wall-endpoint", endpoint: "b" }, { ghost: false });
              } else if ((group === "areas" || isOpenPath(selectedEl)) && verts.length) {
                for (let i = 0; i < verts.length; i++) {
                  drawHandle(verts[i], { kind: "poly-vertex", vertexIndex: i }, { ghost: false });
                }
                const edgeCount = insertableEdgeCount(selectedEl, verts.length);
                for (let i = 0; i < edgeCount; i++) {
                  const v0 = verts[i];
                  const v1 = verts[(i + 1) % verts.length];
                  drawHandle(midpoint(v0, v1), { kind: "poly-ghost", edgeIndex: i }, { ghost: true });
                }
              }
            }

            if (canEditVertices) {
	              const info = getRotateHandleInfo(selectedEl, viewport);
	              const pivot = info.pivotScreen;
	              const baseHandle = info.handleScreen;

	              const interaction = interactionRef.current;
	              const isRotating =
	                interaction.kind === "rotate" &&
	                interaction.targetIds.length === 1 &&
	                interaction.targetIds[0] === selectedEl.id;
	              const baseRadius = isRotating ? interaction.radiusPx : info.radiusPx;
	              const isHot = isRotating || rotateHoverRef.current;

              let handle = baseHandle;
              let deltaDeg: number | null = null;
              let absoluteDeg: number | null = null;
              if (isRotating) {
                const dx = interaction.currentScreen.x - pivot.x;
                const dy = interaction.currentScreen.y - pivot.y;
                const len = Math.hypot(dx, dy);
	                if (len > 1e-6) {
	                  handle = toVector2(pivot.x + (dx / len) * baseRadius, pivot.y + (dy / len) * baseRadius);
	                }
	                deltaDeg = Math.round((interaction.snappedDelta * 180) / Math.PI);
	                if (group !== "walls" && group !== "areas") {
	                  const startElement = interaction.startElements[0];
	                  const currentRotY = normalizeAngleRad(startElement.rotation.y - interaction.snappedDelta);
	                  absoluteDeg = Math.round(normalizeDeg360((-currentRotY * 180) / Math.PI));
	                }
	              }

              ctx2d.save();
              ctx2d.lineWidth = 2;
              ctx2d.strokeStyle = isHot ? selectionSecondary : borderStrong;
              ctx2d.beginPath();
              ctx2d.moveTo(pivot.x, pivot.y);
              ctx2d.lineTo(handle.x, handle.y);
              ctx2d.stroke();

              ctx2d.shadowColor = isHot ? selectionShadow : "rgba(0,0,0,0)";
              ctx2d.shadowBlur = isHot ? 12 : 0;
              ctx2d.fillStyle = handleBase;
              ctx2d.strokeStyle = isHot ? selectionPrimary : borderStrong;
              ctx2d.lineWidth = 2;
              ctx2d.beginPath();
              ctx2d.arc(handle.x, handle.y, 8, 0, Math.PI * 2);
              ctx2d.fill();
              ctx2d.shadowBlur = 0;
              ctx2d.stroke();

              if (deltaDeg !== null) {
                const label = `${deltaDeg}°`;
                const hint = absoluteDeg !== null ? ` (${absoluteDeg}°)` : "";
                const text = `${label}${hint}`;
                ctx2d.font = `12px ${fontFamilySans}`;
                ctx2d.textAlign = "center";
                ctx2d.textBaseline = "middle";
                const metrics = ctx2d.measureText(text);
                const boxW = metrics.width + 18;
                const boxH = 24;
                const x0 = handle.x - boxW / 2;
                const y0 = handle.y - 24;
                ctx2d.fillStyle = accentLabelBg;
                ctx2d.strokeStyle = borderStrong;
                ctx2d.lineWidth = 1;
                ctx2d.beginPath();
                roundRectPath(ctx2d, x0, y0, boxW, boxH, 999);
                ctx2d.fill();
                ctx2d.stroke();
                ctx2d.fillStyle = accentLabelText;
                ctx2d.fillText(text, handle.x, y0 + boxH / 2);
              }

	              ctx2d.restore();
	            }
	          }
	        } else {
	          const canRotateSelection =
	            Boolean(updateElementRef.current) &&
	            !toolSessionRef.current &&
	            interactionModeRef.current === "select";
	          if (canRotateSelection) {
	            const locked = lockedElementIdsRef.current;
	            const rotatable: CompositionElement[] = [];
	            for (const id of selectedIds) {
	              if (hidden.has(id) || locked.has(id)) continue;
	              const el = selectedById.get(id) ?? null;
	              if (el) rotatable.push(el);
	            }

		            const info = rotatable.length ? getSelectionRotateHandleInfo(rotatable, viewport) : null;
		            if (info) {
		              const interaction = interactionRef.current;
		              const isRotating = interaction.kind === "rotate" && selectedIds.length > 1;
		              const isHot = isRotating || rotateHoverRef.current;

		              const pivot = isRotating ? viewport.worldToScreen(interaction.pivot) : info.pivotScreen;
		              const baseRadius = isRotating ? interaction.radiusPx : info.radiusPx;

		              let handle = isRotating ? toVector2(pivot.x, pivot.y - baseRadius) : info.handleScreen;
		              let deltaDeg: number | null = null;
		              if (isRotating) {
		                const dx = interaction.currentScreen.x - pivot.x;
		                const dy = interaction.currentScreen.y - pivot.y;
	                const len = Math.hypot(dx, dy);
	                if (len > 1e-6) {
	                  handle = toVector2(pivot.x + (dx / len) * baseRadius, pivot.y + (dy / len) * baseRadius);
	                }
	                deltaDeg = Math.round((interaction.snappedDelta * 180) / Math.PI);
	              }

	              ctx2d.save();
	              ctx2d.lineWidth = 2;
	              ctx2d.strokeStyle = isHot ? selectionSecondary : borderStrong;
	              ctx2d.beginPath();
	              ctx2d.moveTo(pivot.x, pivot.y);
	              ctx2d.lineTo(handle.x, handle.y);
	              ctx2d.stroke();

	              ctx2d.shadowColor = isHot ? selectionShadow : "rgba(0,0,0,0)";
	              ctx2d.shadowBlur = isHot ? 12 : 0;
	              ctx2d.fillStyle = handleBase;
	              ctx2d.strokeStyle = isHot ? selectionPrimary : borderStrong;
	              ctx2d.lineWidth = 2;
	              ctx2d.beginPath();
	              ctx2d.arc(handle.x, handle.y, 8, 0, Math.PI * 2);
	              ctx2d.fill();
	              ctx2d.shadowBlur = 0;
	              ctx2d.stroke();

	              if (deltaDeg !== null) {
	                const text = `${deltaDeg}°`;
	                ctx2d.font = `12px ${fontFamilySans}`;
	                ctx2d.textAlign = "center";
	                ctx2d.textBaseline = "middle";
	                const metrics = ctx2d.measureText(text);
	                const boxW = metrics.width + 18;
	                const boxH = 24;
	                const x0 = handle.x - boxW / 2;
	                const y0 = handle.y - 24;
	                ctx2d.fillStyle = accentLabelBg;
	                ctx2d.strokeStyle = borderStrong;
	                ctx2d.lineWidth = 1;
	                ctx2d.beginPath();
	                roundRectPath(ctx2d, x0, y0, boxW, boxH, 999);
	                ctx2d.fill();
	                ctx2d.stroke();
	                ctx2d.fillStyle = accentLabelText;
	                ctx2d.fillText(text, handle.x, y0 + boxH / 2);
	              }

	              ctx2d.restore();
	            }
	          }
	        }
	      }

      const session = toolSessionRef.current;
      if (session?.renderOverlay2D) {
        try {
          session.renderOverlay2D({ ctx: ctx2d, viewport });
        } catch (err) {
          console.error("[toolOverlay]", err);
        }
      }

      const interaction = interactionRef.current;
      const interactionModeValue = interactionModeRef.current;
      const spacePressed = spacePressedRef.current;
      const rawHoverId = hoverRef.current;
      const hoverId = rawHoverId && !hidden.has(rawHoverId) ? rawHoverId : null;
      const hoverLocked = hoverId ? lockedElementIdsRef.current.has(hoverId) : false;

      if (interaction.kind === "select-box") {
        const left = Math.min(interaction.startScreen.x, interaction.currentScreen.x);
        const right = Math.max(interaction.startScreen.x, interaction.currentScreen.x);
        const top = Math.min(interaction.startScreen.y, interaction.currentScreen.y);
        const bottom = Math.max(interaction.startScreen.y, interaction.currentScreen.y);
        const rectW = right - left;
        const rectH = bottom - top;
        if (rectW >= 3 || rectH >= 3) {
          ctx2d.save();
          ctx2d.fillStyle = selectionSoftFill;
          ctx2d.strokeStyle = selectionSecondary;
          ctx2d.lineWidth = 1;
          ctx2d.setLineDash([6, 5]);
          ctx2d.fillRect(left, top, rectW, rectH);
          ctx2d.strokeRect(left + 0.5, top + 0.5, rectW, rectH);
          ctx2d.restore();
        }
      }

      const cursor =
        interaction.kind === "pan" ||
        interaction.kind === "drag" ||
        interaction.kind === "rotate" ||
        interaction.kind === "wall-endpoint-drag" ||
        interaction.kind === "poly-vertex-drag" ||
        interaction.kind === "poly-ghost-drag"
          ? "grabbing"
          : interaction.kind === "select-box"
            ? "crosshair"
            : spacePressed
              ? "grab"
              : session
                ? session.getCursor?.() ?? "crosshair"
                : interactionModeValue === "navigate"
                  ? "grab"
                  : rotateHoverRef.current
                    ? "grab"
                    : vertexHoverRef.current
                      ? "grab"
                    : hoverId
                      ? hoverLocked
                        ? "not-allowed"
                        : "move"
                      : "default";

      canvasEl.style.cursor = cursor;
    }

    const ro = new ResizeObserver(resize);
    ro.observe(canvasEl);
    resize();

    function centerOn(point: PlanePoint) {
      if (!Number.isFinite(point.x) || !Number.isFinite(point.z)) return;
      cameraRef.current = { ...cameraRef.current, cx: point.x, cz: point.z };
      requestDraw();
    }

    function makeViewportContext(): Viewport2DContext {
      const w = canvasEl.clientWidth;
      const h = canvasEl.clientHeight;
      const originX = w / 2;
      const originY = h / 2;
      const camera = cameraRef.current;
      const scale = camera.scale;
      const cx = camera.cx;
      const cz = camera.cz;
      const rotation = displayRotationDegreesRef.current;

      const worldToScreen = (p: PlanePoint): Vector2 => {
        const delta = worldDeltaToScreen((p.x - cx) * scale, (p.z - cz) * scale, rotation);
        return toVector2(originX + delta.x, originY + delta.y);
      };
      const screenToWorld = (p: Vector2): PlanePoint => {
        const delta = screenDeltaToWorld(p.x - originX, p.y - originY, rotation);
        return toPlanePoint(delta.x / scale + cx, delta.z / scale + cz);
      };

      return {
        canvas: canvasEl,
        width: w,
        height: h,
        dpr: window.devicePixelRatio || 1,
        worldToScreen,
        screenToWorld,
        centerOn,
        scale,
      };
    }

    function screenToWorld(screen: Vector2): PlanePoint {
      const w = canvasEl.clientWidth;
      const h = canvasEl.clientHeight;
      const originX = w / 2;
      const originY = h / 2;
      const { cx, cz, scale } = cameraRef.current;
      const delta = screenDeltaToWorld(
        screen.x - originX,
        screen.y - originY,
        displayRotationDegreesRef.current,
      );
      return toPlanePoint(delta.x / scale + cx, delta.z / scale + cz);
    }

    function buildToolEvent(
      kind: "down" | "move" | "up" | "cancel" | "dblclick",
      e: PointerEvent,
      buttonsOverride?: number,
    ): EditorToolPointerEvent {
      const rect = canvasEl.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;
      const screen = toVector2(x, y);
      const worldRaw = screenToWorld(screen);
      const shouldSnap = toolSnapToGridRef.current && !e.altKey;
      const world = shouldSnap ? snapPoint(worldRaw, SNAP_STEP) : worldRaw;

      return {
        kind,
        world,
        rawWorld: worldRaw,
        screen,
        button: e.button,
        buttons: typeof buttonsOverride === "number" ? buttonsOverride : e.buttons,
        pointerType: e.pointerType,
        shiftKey: e.shiftKey,
        altKey: e.altKey,
        metaKey: e.metaKey,
        ctrlKey: e.ctrlKey,
      };
    }

    function findNearestWallEndpointSnap(
      worldRaw: PlanePoint,
      viewport: Viewport2DContext,
      excludeElementId?: string,
    ): PlanePoint | null {
      const radius = Math.max(WALL_ENDPOINT_SNAP_MIN_METERS, WALL_ENDPOINT_SNAP_SCREEN_PX / Math.max(1, viewport.scale));
      let best: { point: PlanePoint; distance: number } | null = null;

      for (const el of elementsRef.current) {
        if (excludeElementId && el.id === excludeElementId) continue;
        if (hiddenElementIdsRef.current.has(el.id)) continue;
        const group = elementTypesRef.current[el.type]?.layerGroup ?? "";
        if (group !== "walls") continue;

        const a = readPlanePoint(el.props.a);
        const b = readPlanePoint(el.props.b);
        if (!a || !b) continue;

        for (const point of [a, b]) {
          const distance = Math.hypot(worldRaw.x - point.x, worldRaw.z - point.z);
          if (distance > radius) continue;
          if (!best || distance < best.distance) best = { point, distance };
        }
      }

      return best?.point ?? null;
    }

    function snapWallEndpointEditPoint(
      worldRaw: PlanePoint,
      viewport: Viewport2DContext,
      excludeElementId: string,
      altKey: boolean,
    ): PlanePoint {
      if (altKey) return worldRaw;
      const endpointSnap = findNearestWallEndpointSnap(worldRaw, viewport, excludeElementId);
      if (endpointSnap) return endpointSnap;
      return toolSnapToGridRef.current ? snapPoint(worldRaw, SNAP_STEP) : worldRaw;
    }

    function toToolEvent(
      kind: "down" | "move" | "up" | "cancel" | "dblclick",
      e: PointerEvent,
      buttonsOverride?: number,
    ): void {
      const session = toolSessionRef.current;
      if (!session?.onPointerEvent) return;
      session.onPointerEvent(buildToolEvent(kind, e, buttonsOverride));
      requestDraw();
    }

    function hitTestElement(el: CompositionElement, world: PlanePoint, viewport: Viewport2DContext): boolean {
      const def = elementTypesRef.current[el.type];
      if (def?.hitTest2D) {
        try {
          return Boolean(def.hitTest2D({ element: el, world, viewport }));
        } catch (err) {
          console.error(`[hitTest2D:${el.type}]`, err);
        }
      }

      const verts = editorVertices(el);
      if (isOpenPath(el)) {
        const threshold = Math.max(readNumber(el.props.width, 0.12) / 2, 10 / Math.max(1, viewport.scale));
        return verts.some((vertex, index) => index > 0 && distPointToSegment(world, verts[index - 1], vertex) <= threshold);
      }
      if (verts.length) return pointInPolygon(world, verts);

      const a = readPlanePoint(el.props.a);
      const b = readPlanePoint(el.props.b);
      if (a && b) {
        const widthWorld = Math.max(0.04, readNumber(el.props.width, 0.12));
        const threshold = Math.max(widthWorld / 2, 10 / Math.max(1, viewport.scale));
        return distPointToSegment(world, a, b) <= threshold;
      }

      const p = toPlanePoint(el.position.x, el.position.z);
      const radius = clamp(12 / Math.max(1, viewport.scale), 0.08, 0.6);
      return Math.hypot(world.x - p.x, world.z - p.z) <= radius;
    }

    function findHitElement(world: PlanePoint): string | null {
      const viewport = makeViewportContext();
      const hidden = hiddenElementIdsRef.current;

      const elementRank = (el: CompositionElement): number => {
        const group = elementTypesRef.current[el.type]?.layerGroup ?? "";
        if (group === "background") {
          const mode = el.props?.mode;
          if (mode === "tracing") return 0.5;
          return -1;
        }
        if (group === "areas") return 0;
        if (group === "walls") return 1;
        return 2;
      };

      const ordered = elementsRef.current
        .map((el, idx) => ({ el, idx }))
        .sort((a, b) => elementRank(a.el) - elementRank(b.el) || a.idx - b.idx)
        .map((v) => v.el);

      for (let i = ordered.length - 1; i >= 0; i--) {
        const el = ordered[i];
        if (hidden.has(el.id)) continue;
        if (hitTestElement(el, world, viewport)) return el.id;
      }
      return null;
    }

    function elementScreenBounds(
      el: CompositionElement,
      viewport: Viewport2DContext,
    ): { minX: number; minY: number; maxX: number; maxY: number } {
      const verts = editorVertices(el);
      if (verts.length) {
        const pts = verts.map((p) => viewport.worldToScreen(p));
        return {
          minX: Math.min(...pts.map((p) => p.x)),
          maxX: Math.max(...pts.map((p) => p.x)),
          minY: Math.min(...pts.map((p) => p.y)),
          maxY: Math.max(...pts.map((p) => p.y)),
        };
      }

      const a = readPlanePoint(el.props.a);
      const b = readPlanePoint(el.props.b);
      if (a && b) {
        const pa = viewport.worldToScreen(a);
        const pb = viewport.worldToScreen(b);
        const widthWorld = Math.max(0.04, readNumber(el.props.width, 0.12));
        const pad = Math.max(10, (widthWorld * viewport.scale) / 2 + 6);
        return {
          minX: Math.min(pa.x, pb.x) - pad,
          maxX: Math.max(pa.x, pb.x) + pad,
          minY: Math.min(pa.y, pb.y) - pad,
          maxY: Math.max(pa.y, pb.y) + pad,
        };
      }

      const p = viewport.worldToScreen(toPlanePoint(el.position.x, el.position.z));
      const pad = 14;
      return { minX: p.x - pad, maxX: p.x + pad, minY: p.y - pad, maxY: p.y + pad };
    }

    function findElementsInScreenRect(a: Vector2, b: Vector2): string[] {
      const left = Math.min(a.x, b.x);
      const right = Math.max(a.x, b.x);
      const top = Math.min(a.y, b.y);
      const bottom = Math.max(a.y, b.y);

      const viewport = makeViewportContext();
      const out: string[] = [];
      for (const el of elementsRef.current) {
        if (hiddenElementIdsRef.current.has(el.id)) continue;
        const bounds = elementScreenBounds(el, viewport);
        const intersects = !(bounds.maxX < left || bounds.minX > right || bounds.maxY < top || bounds.minY > bottom);
        if (!intersects) continue;
        if (isOpenPath(el)) {
          const points = editorVertices(el).map(viewport.worldToScreen);
          if (!points.some((end, index) => index > 0 &&
            segmentIntersectsRect(points[index - 1], end, left, right, top, bottom))) continue;
        }
        out.push(el.id);
      }
      return out;
    }

    function translateElement(el: CompositionElement, delta: PlanePoint): CompositionElementPatch {
      const def = elementTypesRef.current[el.type];
      if (def?.translate2D) {
        try {
          return def.translate2D({ element: el, delta }) ?? {};
        } catch (err) {
          console.error(`[translate2D:${el.type}]`, err);
        }
      }

      const propsPatch: Record<string, unknown> = {};

      const a = readPlanePoint(el.props.a);
      const b = readPlanePoint(el.props.b);
      const vertices = editorVertices(el);

      if (a) propsPatch.a = add(a, delta);
      if (b) propsPatch.b = add(b, delta);
      if (vertices.length) propsPatch.vertices = vertices.map((p) => add(p, delta));

      const patch: CompositionElementPatch = {
        position: { x: el.position.x + delta.x, z: el.position.z + delta.z },
      };
      if (Object.keys(propsPatch).length > 0) patch.props = propsPatch;
      return patch;
    }

	    function getRotateHandleInfo(el: CompositionElement, viewport: Viewport2DContext): {
	      pivotWorld: PlanePoint;
	      pivotScreen: Vector2;
	      handleScreen: Vector2;
	      hitRadiusPx: number;
	      radiusPx: number;
	    } {
      const pivotWorld = toPlanePoint(el.position.x, el.position.z);
      const pivotScreen = viewport.worldToScreen(pivotWorld);

      const verts = editorVertices(el);
      const a = readPlanePoint(el.props.a);
      const b = readPlanePoint(el.props.b);

      const points: PlanePoint[] = [];
      if (verts.length) points.push(...verts);
      else if (a && b) points.push(a, b);
      else points.push(pivotWorld);

      const pts = points.map((p) => viewport.worldToScreen(p));
      let minX = Math.min(...pts.map((p) => p.x));
      let maxX = Math.max(...pts.map((p) => p.x));
      let minY = Math.min(...pts.map((p) => p.y));
      let maxY = Math.max(...pts.map((p) => p.y));

      if (pts.length === 1) {
        minX = pivotScreen.x - 18;
        maxX = pivotScreen.x + 18;
        minY = pivotScreen.y - 18;
        maxY = pivotScreen.y + 18;
      }

      const extent = Math.max(maxX - minX, maxY - minY, 36);
      const radiusPx = Math.max(34, Math.min(92, extent / 2 + 34));
      const baseAngle = -Math.PI / 2;
      const angle = baseAngle - el.rotation.y;
      const handleScreen = toVector2(pivotScreen.x + Math.cos(angle) * radiusPx, pivotScreen.y + Math.sin(angle) * radiusPx);
	      const hitRadiusPx = 12;
	      return { pivotWorld, pivotScreen, handleScreen, hitRadiusPx, radiusPx };
	    }

	    function elementWorldPointsForBounds(el: CompositionElement): PlanePoint[] {
	      const verts = editorVertices(el);
	      if (verts.length) return verts;
	      const a = readPlanePoint(el.props.a);
	      const b = readPlanePoint(el.props.b);
	      if (a && b) return [a, b];
	      return [toPlanePoint(el.position.x, el.position.z)];
	    }

	    function getSelectionPivotWorld(selection: CompositionElement[]): PlanePoint | null {
	      if (selection.length === 0) return null;
	      const points = selection.flatMap((el) => elementWorldPointsForBounds(el));
	      if (points.length === 0) return null;

	      let minX = points[0].x;
	      let maxX = points[0].x;
	      let minZ = points[0].z;
	      let maxZ = points[0].z;
	      for (let i = 1; i < points.length; i++) {
	        const p = points[i];
	        if (p.x < minX) minX = p.x;
	        if (p.x > maxX) maxX = p.x;
	        if (p.z < minZ) minZ = p.z;
	        if (p.z > maxZ) maxZ = p.z;
	      }
	      return { x: (minX + maxX) / 2, z: (minZ + maxZ) / 2 };
	    }

	    function getSelectionRotateHandleInfo(
	      selection: CompositionElement[],
	      viewport: Viewport2DContext,
	    ): {
	      pivotWorld: PlanePoint;
	      pivotScreen: Vector2;
	      handleScreen: Vector2;
	      hitRadiusPx: number;
	      radiusPx: number;
	    } | null {
	      const points = selection.flatMap((el) => elementWorldPointsForBounds(el));
	      if (points.length === 0) return null;

	      let minXw = points[0].x;
	      let maxXw = points[0].x;
	      let minZw = points[0].z;
	      let maxZw = points[0].z;
	      for (let i = 1; i < points.length; i++) {
	        const p = points[i];
	        if (p.x < minXw) minXw = p.x;
	        if (p.x > maxXw) maxXw = p.x;
	        if (p.z < minZw) minZw = p.z;
	        if (p.z > maxZw) maxZw = p.z;
	      }

	      const pivotWorld = { x: (minXw + maxXw) / 2, z: (minZw + maxZw) / 2 };
	      const pivotScreen = viewport.worldToScreen(pivotWorld);

	      const pts = points.map((p) => viewport.worldToScreen(p));
	      let minX = Math.min(...pts.map((p) => p.x));
	      let maxX = Math.max(...pts.map((p) => p.x));
	      let minY = Math.min(...pts.map((p) => p.y));
	      let maxY = Math.max(...pts.map((p) => p.y));

	      if (pts.length === 1) {
	        minX = pivotScreen.x - 18;
	        maxX = pivotScreen.x + 18;
	        minY = pivotScreen.y - 18;
	        maxY = pivotScreen.y + 18;
	      }

	      const extent = Math.max(maxX - minX, maxY - minY, 36);
	      const radiusPx = Math.max(34, Math.min(92, extent / 2 + 34));
	      const baseAngle = -Math.PI / 2;
	      const handleScreen = toVector2(
	        pivotScreen.x + Math.cos(baseAngle) * radiusPx,
	        pivotScreen.y + Math.sin(baseAngle) * radiusPx,
	      );
	      const hitRadiusPx = 12;
	      return { pivotWorld, pivotScreen, handleScreen, hitRadiusPx, radiusPx };
	    }

	    function dist2(a: Vector2, b: Vector2): number {
	      const dx = a.x - b.x;
	      const dy = a.y - b.y;
	      return dx * dx + dy * dy;
    }

    function getVertexHandleHit(el: CompositionElement, viewport: Viewport2DContext, screen: Vector2): VertexHandleHit | null {
      const group = elementTypesRef.current[el.type]?.layerGroup ?? "";

      const handleHitRadiusPx = 12;
      const ghostHitRadiusPx = 10;

      if (group === "walls") {
        const a = readPlanePoint(el.props.a);
        const b = readPlanePoint(el.props.b);
        if (!a || !b) return null;
        const pa = viewport.worldToScreen(a);
        if (dist2(screen, pa) <= handleHitRadiusPx * handleHitRadiusPx) return { kind: "wall-endpoint", endpoint: "a" };
        const pb = viewport.worldToScreen(b);
        if (dist2(screen, pb) <= handleHitRadiusPx * handleHitRadiusPx) return { kind: "wall-endpoint", endpoint: "b" };
        return null;
      }

      if (group === "areas" || isOpenPath(el)) {
        const vertices = editorVertices(el);
        if (!vertices.length) return null;
        for (let i = 0; i < vertices.length; i++) {
          const p = viewport.worldToScreen(vertices[i]);
          if (dist2(screen, p) <= handleHitRadiusPx * handleHitRadiusPx) return { kind: "poly-vertex", vertexIndex: i };
        }
        const edgeCount = insertableEdgeCount(el, vertices.length);
        for (let i = 0; i < edgeCount; i++) {
          const v0 = vertices[i];
          const v1 = vertices[(i + 1) % vertices.length];
          const p = viewport.worldToScreen(midpoint(v0, v1));
          if (dist2(screen, p) <= ghostHitRadiusPx * ghostHitRadiusPx) return { kind: "poly-ghost", edgeIndex: i };
        }
        return null;
      }

      return null;
    }

    function normalizeAngleRad(angle: number): number {
      return Math.atan2(Math.sin(angle), Math.cos(angle));
    }

	    function normalizeDeg360(deg: number): number {
	      const d = deg % 360;
	      return d < 0 ? d + 360 : d;
	    }

	    function buildRotationPatch(startElement: CompositionElement, pivot: PlanePoint, deltaRad: number): CompositionElementPatch {
	      const startPos = toPlanePoint(startElement.position.x, startElement.position.z);
	      const nextPos = rotateAround(startPos, pivot, deltaRad);
	      const patch: CompositionElementPatch = { position: { x: nextPos.x, z: nextPos.z } };

	      const vertices = editorVertices(startElement);
	      if (vertices.length) {
	        patch.props = { vertices: vertices.map((p) => rotateAround(p, pivot, deltaRad)) };
	        return patch;
	      }

	      const a = readPlanePoint(startElement.props.a);
	      const b = readPlanePoint(startElement.props.b);
	      if (a || b) {
	        const propsPatch: Record<string, unknown> = {};
	        if (a) propsPatch.a = rotateAround(a, pivot, deltaRad);
	        if (b) propsPatch.b = rotateAround(b, pivot, deltaRad);
	        patch.props = propsPatch;
	        return patch;
	      }

	      patch.rotation = { y: startElement.rotation.y - deltaRad };
	      return patch;
	    }

    function handlePointerDown(e: PointerEvent) {
      e.preventDefault();
      if (enableKeyboardShortcutsRef.current) canvasEl.focus({ preventScroll: true });
      canvasEl.setPointerCapture(e.pointerId);

      const spacePressed = spacePressedRef.current;
      const mode = interactionModeRef.current;
      const session = toolSessionRef.current;
      const panRequested =
        spacePressed ||
        e.button === 1 ||
        e.button === 2 ||
        (mode === "navigate" && e.button === 0);

      const rect = canvasEl.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;
      const screen = toVector2(x, y);
      const world = screenToWorld(screen);
      const toolDownEvent = session?.onPointerEvent ? buildToolEvent("down", e) : null;
      const toolCapturesPointer =
        Boolean(session?.onPointerEvent) &&
        (session?.shouldCapturePointer ? session.shouldCapturePointer(toolDownEvent!) : !panRequested);

      if (toolCapturesPointer) {
        onBeginUndoGroupRef.current?.();
        interactionRef.current = { kind: "tool", pointerId: e.pointerId };
        session?.onPointerEvent?.(toolDownEvent!);
        requestDraw();
        return;
      }

      if (panRequested) {
        interactionRef.current = {
          kind: "pan",
          pointerId: e.pointerId,
          startScreen: screen,
          startCamera: { ...cameraRef.current },
          startedByLeft: e.button === 0 && !spacePressed,
          forwardClickToTool: Boolean(session?.onPointerEvent && !session.shouldCapturePointer && e.button === 0 && !spacePressed),
          moved: e.button !== 0,
        };
        requestDraw();
        return;
      }

      const selectedIds = selectedRef.current;
      const primaryId = selectedIds.length === 1 ? selectedIds[0] : null;
      if (
        primaryId &&
        !hiddenElementIdsRef.current.has(primaryId) &&
        !lockedElementIdsRef.current.has(primaryId) &&
        !session &&
        !spacePressed &&
        mode === "select" &&
        e.button === 0
      ) {
        const selectedEl = elementsRef.current.find((it) => it.id === primaryId) ?? null;
        if (selectedEl) {
          const viewport = makeViewportContext();
          const vertexHit = getVertexHandleHit(selectedEl, viewport, screen);
          if (vertexHit && updateElementRef.current) {
            if (vertexHit.kind === "wall-endpoint") {
              const a = readPlanePoint(selectedEl.props.a);
              const b = readPlanePoint(selectedEl.props.b);
              if (a && b) {
                onBeginUndoGroupRef.current?.();
                interactionRef.current = {
                  kind: "wall-endpoint-drag",
                  pointerId: e.pointerId,
                  elementId: primaryId,
                  startElement: selectedEl,
                  endpoint: vertexHit.endpoint,
                  startA: a,
                  startB: b,
                };
                rotateHoverRef.current = false;
                vertexHoverRef.current = null;
                requestDraw();
                return;
              }
            }

            if (vertexHit.kind === "poly-vertex" || vertexHit.kind === "poly-ghost") {
              const vertices = editorVertices(selectedEl);
              if (vertices.length) {
                onBeginUndoGroupRef.current?.();
                if (vertexHit.kind === "poly-vertex") {
                  interactionRef.current = {
                    kind: "poly-vertex-drag",
                    pointerId: e.pointerId,
                    elementId: primaryId,
                    startElement: selectedEl,
                    vertexIndex: vertexHit.vertexIndex,
                    startVertices: vertices,
                  };
                } else {
                  interactionRef.current = {
                    kind: "poly-ghost-drag",
                    pointerId: e.pointerId,
                    elementId: primaryId,
                    startElement: selectedEl,
                    edgeIndex: vertexHit.edgeIndex,
                    startVertices: vertices,
                    startScreen: screen,
                    activated: false,
                  };
                }
                rotateHoverRef.current = false;
                vertexHoverRef.current = null;
                requestDraw();
                return;
              }
            }
          }

          const info = getRotateHandleInfo(selectedEl, viewport);
          if (dist2(screen, info.handleScreen) <= info.hitRadiusPx * info.hitRadiusPx) {
            const pivot = info.pivotWorld;
            const startAngle = Math.atan2(world.z - pivot.z, world.x - pivot.x);
	            onBeginUndoGroupRef.current?.();
	            interactionRef.current = {
	              kind: "rotate",
	              pointerId: e.pointerId,
	              pivot,
	              startAngle,
	              startElements: [selectedEl],
	              targetIds: [primaryId],
	              currentScreen: screen,
	              snappedDelta: 0,
	              stepDeg: 15,
	              radiusPx: info.radiusPx,
	            };
            rotateHoverRef.current = false;
            requestDraw();
            return;
	          }
	        }
	      }

	      if (
	        selectedIds.length > 1 &&
	        updateElementRef.current &&
	        !session &&
	        !spacePressed &&
	        mode === "select" &&
	        e.button === 0
	      ) {
	        const locked = lockedElementIdsRef.current;
	        const hidden = hiddenElementIdsRef.current;
	        const startElements: CompositionElement[] = [];
	        const targetIds: string[] = [];
	        for (const id of selectedIds) {
	          if (hidden.has(id) || locked.has(id)) continue;
	          const el = elementsRef.current.find((it) => it.id === id) ?? null;
	          if (!el) continue;
	          startElements.push(el);
	          targetIds.push(id);
	        }

	        if (startElements.length > 0) {
	          const viewport = makeViewportContext();
	          const info = getSelectionRotateHandleInfo(startElements, viewport);
	          if (info && dist2(screen, info.handleScreen) <= info.hitRadiusPx * info.hitRadiusPx) {
	            const pivot = info.pivotWorld;
	            const startAngle = Math.atan2(world.z - pivot.z, world.x - pivot.x);
	            onBeginUndoGroupRef.current?.();
		            interactionRef.current = {
		              kind: "rotate",
		              pointerId: e.pointerId,
		              pivot,
		              startAngle,
		              startElements,
		              targetIds,
		              currentScreen: screen,
		              snappedDelta: 0,
		              stepDeg: 15,
		              radiusPx: info.radiusPx,
		            };
	            rotateHoverRef.current = false;
	            vertexHoverRef.current = null;
	            requestDraw();
	            return;
	          }
	        }
	      }

      if (e.button !== 0) return;

      const hitId = findHitElement(world);
      if (hitId) {
        const prevSelected = selectedRef.current;
        const multiKey = e.metaKey || e.ctrlKey;
        let nextSelected = prevSelected;
        let toggleOffId: string | null = null;
        let selectOnlyOnClickId: string | null = null;

        if (multiKey) {
          if (prevSelected.includes(hitId)) toggleOffId = hitId;
          else nextSelected = [...prevSelected, hitId];
        } else {
          if (prevSelected.includes(hitId)) {
            nextSelected = prevSelected;
            if (prevSelected.length > 1) selectOnlyOnClickId = hitId;
          } else {
            nextSelected = [hitId];
          }
        }

        if (nextSelected !== prevSelected) {
          selectedRef.current = nextSelected;
          onSelectRef.current?.(nextSelected);
        }

        const startElements: CompositionElement[] = [];
        const targetIds: string[] = [];
        for (const id of nextSelected) {
          const el = elementsRef.current.find((it) => it.id === id) ?? null;
          if (!el) continue;
          startElements.push(el);
          targetIds.push(id);
        }

        if (startElements.length > 0 && updateElementRef.current) {
          onBeginUndoGroupRef.current?.();
          interactionRef.current = {
            kind: "drag",
            pointerId: e.pointerId,
            startElements,
            targetIds,
            startScreen: screen,
            startWorldSnapped: snapPoint(world, SNAP_STEP),
            moved: false,
            duplicateRequested: e.altKey,
            duplicated: false,
            toggleOffId,
            selectOnlyOnClickId,
          };
        } else {
          interactionRef.current = { kind: "none" };
        }
        requestDraw();
        return;
      }

      if (mode === "select") {
        interactionRef.current = {
          kind: "select-box",
          pointerId: e.pointerId,
          startScreen: screen,
          currentScreen: screen,
          additive: e.metaKey || e.ctrlKey,
          baseSelection: [...selectedRef.current],
        };
      } else {
        interactionRef.current = { kind: "none" };
      }
      requestDraw();
    }

    function handlePointerMove(e: PointerEvent) {
      e.preventDefault();

      const interaction = interactionRef.current;

      const rect = canvasEl.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;
      const screen = toVector2(x, y);

      if (interaction.kind === "tool") {
        toToolEvent("move", e);
        return;
      }

      if (interaction.kind === "rotate") {
        if (interaction.pointerId !== e.pointerId) return;

        const world = screenToWorld(screen);
        const currentAngle = Math.atan2(world.z - interaction.pivot.z, world.x - interaction.pivot.x);
        const rawDelta = normalizeAngleRad(currentAngle - interaction.startAngle);

        const stepDeg = e.shiftKey ? 5 : 15;
        const stepRad = (stepDeg * Math.PI) / 180;
        const snappedDelta = e.altKey ? rawDelta : Math.round(rawDelta / stepRad) * stepRad;

	        interaction.currentScreen = screen;
	        interaction.snappedDelta = snappedDelta;
	        interaction.stepDeg = stepDeg;

	        pendingRotatePatch = interaction.startElements.map((el, idx) => {
	          const id = interaction.targetIds[idx] ?? el.id;
	          return { id, patch: buildRotationPatch(el, interaction.pivot, snappedDelta) };
	        });
	        if (!rotateRaf) {
	          rotateRaf = requestAnimationFrame(() => {
	            rotateRaf = 0;
	            flushRotatePatch();
          });
        }
        requestDraw();
        return;
      }

      if (interaction.kind === "wall-endpoint-drag") {
        if (interaction.pointerId !== e.pointerId) return;
        const viewport = makeViewportContext();
        const worldRaw = viewport.screenToWorld(screen);
        const world = snapWallEndpointEditPoint(worldRaw, viewport, interaction.elementId, e.altKey);

        const nextA = interaction.endpoint === "a" ? world : interaction.startA;
        const nextB = interaction.endpoint === "b" ? world : interaction.startB;
        const nextPos = midpoint(nextA, nextB);

        pendingVertexPatch = {
          id: interaction.elementId,
          patch: { position: { x: nextPos.x, z: nextPos.z }, props: { a: nextA, b: nextB } },
        };
        if (!vertexRaf) {
          vertexRaf = requestAnimationFrame(() => {
            vertexRaf = 0;
            flushVertexPatch();
          });
        }
        requestDraw();
        return;
      }

      if (interaction.kind === "poly-ghost-drag") {
        if (interaction.pointerId !== e.pointerId) return;

        const dx = screen.x - interaction.startScreen.x;
        const dy = screen.y - interaction.startScreen.y;
        const movedNow = dx * dx + dy * dy >= 9;

        if (!interaction.activated && !movedNow) return;

        const viewport = makeViewportContext();
        const worldRaw = viewport.screenToWorld(screen);
        const shouldSnap = toolSnapToGridRef.current && !e.altKey;
        const world = shouldSnap ? snapPoint(worldRaw, SNAP_STEP) : worldRaw;

        if (!interaction.activated) {
          const insertedIndex = interaction.edgeIndex + 1;
          const nextVertices = interaction.startVertices.slice();
          nextVertices.splice(insertedIndex, 0, world);

          interactionRef.current = {
            kind: "poly-vertex-drag",
            pointerId: interaction.pointerId,
            elementId: interaction.elementId,
            startElement: interaction.startElement,
            vertexIndex: insertedIndex,
            startVertices: nextVertices,
          };
        }
      }

      if (interactionRef.current.kind === "poly-vertex-drag") {
        const current = interactionRef.current;
        if (current.pointerId !== e.pointerId) return;

        const viewport = makeViewportContext();
        const worldRaw = viewport.screenToWorld(screen);
        const shouldSnap = toolSnapToGridRef.current && !e.altKey;
        const world = shouldSnap ? snapPoint(worldRaw, SNAP_STEP) : worldRaw;

        const nextVertices = current.startVertices.map((p, idx) => (idx === current.vertexIndex ? world : p));
        const open = isOpenPath(current.startElement);
        if (open && [nextVertices[current.vertexIndex - 1], nextVertices[current.vertexIndex + 1]]
          .some(neighbor => neighbor && neighbor.x === world.x && neighbor.z === world.z)) return;
        const nextPos = open ? averageVertex(nextVertices) : polygonCentroid(nextVertices);

        pendingVertexPatch = {
          id: current.elementId,
          patch: { position: { x: nextPos.x, z: nextPos.z }, props: { vertices: nextVertices } },
        };
        if (!vertexRaf) {
          vertexRaf = requestAnimationFrame(() => {
            vertexRaf = 0;
            flushVertexPatch();
          });
        }
        requestDraw();
        return;
      }

      if (interaction.kind === "select-box") {
        if (interaction.pointerId !== e.pointerId) return;
        interaction.currentScreen = screen;
        requestDraw();
        return;
      }

      if (interaction.kind === "pan") {
        if (interaction.pointerId !== e.pointerId) return;
        const dx = screen.x - interaction.startScreen.x;
        const dy = screen.y - interaction.startScreen.y;
        if (!interaction.moved && dx * dx + dy * dy >= 9) interaction.moved = true;
        if (!interaction.moved) return;

        const start = interaction.startCamera;
        const next = panNavigation({ center: { x: start.cx, y: start.cz }, scale: start.scale }, { x: dx, y: dy }, displayRotationDegreesRef.current);
        cameraRef.current.cx = next.center.x;
        cameraRef.current.cz = next.center.y;
        requestDraw();
        return;
      }

      if (interaction.kind === "drag") {
        if (interaction.pointerId !== e.pointerId) return;
        const dx = screen.x - interaction.startScreen.x;
        const dy = screen.y - interaction.startScreen.y;
        const movedNow = dx * dx + dy * dy >= 9;
        if (!interaction.moved && movedNow) {
          interaction.moved = true;
          interaction.toggleOffId = null;
          interaction.selectOnlyOnClickId = null;

          if (!interaction.duplicated && (interaction.duplicateRequested || e.altKey) && duplicateElementsRef.current) {
            const nextIds = duplicateElementsRef.current(interaction.startElements);
            if (nextIds.length === interaction.startElements.length) {
              interaction.targetIds = nextIds;
              interaction.duplicated = true;
              selectedRef.current = nextIds;
              onSelectRef.current?.(nextIds);
            }
          }
        }
        if (!interaction.moved) return;

        const world = snapPoint(screenToWorld(screen), SNAP_STEP);
        const delta = sub(world, interaction.startWorldSnapped);

        pendingDragPatch = interaction.startElements.map((el, idx) => {
          const id = interaction.targetIds[idx] ?? el.id;
          return { id, patch: translateElement(el, delta) };
        });
        if (!dragRaf) {
          dragRaf = requestAnimationFrame(() => {
            dragRaf = 0;
            flushDragPatch();
          });
        }
        return;
      }

      if (toolSessionRef.current && !spacePressedRef.current) {
        toToolEvent("move", e);
        return;
      }

      if (!toolSessionRef.current && !spacePressedRef.current) {
        const world = screenToWorld(screen);
        const hitId = findHitElement(world);
        if (hitId !== hoverRef.current) {
          hoverRef.current = hitId;
          requestDraw();
        }

	        const selectedIds = selectedRef.current;
	        const primaryId = selectedIds.length === 1 ? selectedIds[0] : null;
	        if (primaryId && interactionModeRef.current === "select") {
	          if (hiddenElementIdsRef.current.has(primaryId) || lockedElementIdsRef.current.has(primaryId)) {
	            if (rotateHoverRef.current) {
	              rotateHoverRef.current = false;
	              requestDraw();
	            }
            if (vertexHoverRef.current) {
              vertexHoverRef.current = null;
              requestDraw();
            }
            return;
          }
          const selectedEl = elementsRef.current.find((it) => it.id === primaryId) ?? null;
          if (selectedEl) {
            const viewport = makeViewportContext();
            const info = getRotateHandleInfo(selectedEl, viewport);
            const overRotate = dist2(screen, info.handleScreen) <= info.hitRadiusPx * info.hitRadiusPx;
            if (overRotate !== rotateHoverRef.current) {
              rotateHoverRef.current = overRotate;
              requestDraw();
            }

            const overVertex = getVertexHandleHit(selectedEl, viewport, screen);
            const same =
              (vertexHoverRef.current?.kind ?? null) === (overVertex?.kind ?? null) &&
              (vertexHoverRef.current?.kind === "wall-endpoint"
                ? vertexHoverRef.current.endpoint === (overVertex as Extract<VertexHandleHit, { kind: "wall-endpoint" }> | null)?.endpoint
                : vertexHoverRef.current?.kind === "poly-vertex"
                  ? vertexHoverRef.current.vertexIndex ===
                    (overVertex as Extract<VertexHandleHit, { kind: "poly-vertex" }> | null)?.vertexIndex
                  : vertexHoverRef.current?.kind === "poly-ghost"
                    ? vertexHoverRef.current.edgeIndex === (overVertex as Extract<VertexHandleHit, { kind: "poly-ghost" }> | null)?.edgeIndex
                    : overVertex === null);
	            if (!same) {
	              vertexHoverRef.current = overVertex;
	              requestDraw();
	            }
	          }
	        } else if (selectedIds.length > 1 && interactionModeRef.current === "select") {
	          const locked = lockedElementIdsRef.current;
	          const hidden = hiddenElementIdsRef.current;
	          const rotatable: CompositionElement[] = [];
	          for (const id of selectedIds) {
	            if (hidden.has(id) || locked.has(id)) continue;
	            const el = elementsRef.current.find((it) => it.id === id) ?? null;
	            if (el) rotatable.push(el);
	          }

	          const viewport = makeViewportContext();
	          const info = rotatable.length ? getSelectionRotateHandleInfo(rotatable, viewport) : null;
	          const overRotate = info ? dist2(screen, info.handleScreen) <= info.hitRadiusPx * info.hitRadiusPx : false;
	          if (overRotate !== rotateHoverRef.current) {
	            rotateHoverRef.current = overRotate;
	            requestDraw();
	          }
	          if (vertexHoverRef.current) {
	            vertexHoverRef.current = null;
	            requestDraw();
	          }
	        } else {
	          if (rotateHoverRef.current) {
	            rotateHoverRef.current = false;
	            requestDraw();
          }
          if (vertexHoverRef.current) {
            vertexHoverRef.current = null;
            requestDraw();
          }
        }
      }
    }

    function handlePointerUp(e: PointerEvent) {
      e.preventDefault();

      const interaction = interactionRef.current;
      if (interaction.kind === "tool") {
        toToolEvent("up", e);
        onEndUndoGroupRef.current?.();
        interactionRef.current = { kind: "none" };
        return;
      }

      if (interaction.kind === "rotate") {
        if (interaction.pointerId !== e.pointerId) return;
        flushRotatePatch();
        onEndUndoGroupRef.current?.();
        interactionRef.current = { kind: "none" };
        requestDraw();
        return;
      }

      if (
        interaction.kind === "wall-endpoint-drag" ||
        interaction.kind === "poly-vertex-drag" ||
        interaction.kind === "poly-ghost-drag"
      ) {
        if (interaction.pointerId !== e.pointerId) return;
        flushVertexPatch();
        onEndUndoGroupRef.current?.();
        interactionRef.current = { kind: "none" };
        requestDraw();
        return;
      }

      if (interaction.kind === "select-box") {
        if (interaction.pointerId !== e.pointerId) return;

        const left = Math.min(interaction.startScreen.x, interaction.currentScreen.x);
        const right = Math.max(interaction.startScreen.x, interaction.currentScreen.x);
        const top = Math.min(interaction.startScreen.y, interaction.currentScreen.y);
        const bottom = Math.max(interaction.startScreen.y, interaction.currentScreen.y);
        const rectW = right - left;
        const rectH = bottom - top;

        let nextSelection: string[] = [];
        if (rectW < 3 && rectH < 3) {
          nextSelection = interaction.additive ? interaction.baseSelection : [];
        } else {
          const hits = findElementsInScreenRect(interaction.startScreen, interaction.currentScreen);
          if (interaction.additive) {
            const set = new Set(interaction.baseSelection);
            for (const id of hits) set.add(id);
            nextSelection = Array.from(set);
          } else {
            nextSelection = hits;
          }
        }

        selectedRef.current = nextSelection;
        onSelectRef.current?.(nextSelection);
        interactionRef.current = { kind: "none" };
        requestDraw();
        return;
      }

      if (interaction.kind === "pan") {
        if (interaction.pointerId !== e.pointerId) return;
        if (interaction.forwardClickToTool && interaction.startedByLeft && !interaction.moved && interactionModeRef.current === "navigate") {
          toToolEvent("down", e, 1);
          toToolEvent("up", e, 0);
        }
        if (interaction.startedByLeft && !interaction.moved && interactionModeRef.current === "select") {
          selectedRef.current = [];
          onSelectRef.current?.([]);
        }
        interactionRef.current = { kind: "none" };
        requestDraw();
        return;
      }

      if (interaction.kind === "drag") {
        if (interaction.pointerId !== e.pointerId) return;
        flushDragPatch();
        if (!interaction.moved) {
          if (interaction.toggleOffId) {
            const next = selectedRef.current.filter((id) => id !== interaction.toggleOffId);
            selectedRef.current = next;
            onSelectRef.current?.(next);
          } else if (interaction.selectOnlyOnClickId) {
            const next = [interaction.selectOnlyOnClickId];
            selectedRef.current = next;
            onSelectRef.current?.(next);
          }
        }
        onEndUndoGroupRef.current?.();
        interactionRef.current = { kind: "none" };
        requestDraw();
        return;
      }
    }

    function handlePointerCancel(e: PointerEvent) {
      e.preventDefault();

      const interaction = interactionRef.current;
      if (interaction.kind === "tool") {
        toToolEvent("cancel", e);
      }
      if (
        interaction.kind === "tool" ||
        interaction.kind === "drag" ||
        interaction.kind === "rotate" ||
        interaction.kind === "wall-endpoint-drag" ||
        interaction.kind === "poly-vertex-drag" ||
        interaction.kind === "poly-ghost-drag"
      ) {
        if (interaction.kind === "rotate") flushRotatePatch();
        if (interaction.kind === "drag") flushDragPatch();
        if (
          interaction.kind === "wall-endpoint-drag" ||
          interaction.kind === "poly-vertex-drag" ||
          interaction.kind === "poly-ghost-drag"
        ) {
          flushVertexPatch();
        }
        onEndUndoGroupRef.current?.();
      }
      interactionRef.current = { kind: "none" };
      requestDraw();
    }

    function handleDoubleClick(e: MouseEvent) {
      const session = toolSessionRef.current;
      if (session?.onPointerEvent && !spacePressedRef.current) {
        const rect = canvasEl.getBoundingClientRect();
        const x = e.clientX - rect.left;
        const y = e.clientY - rect.top;
        const screen = toVector2(x, y);
        const world = screenToWorld(screen);

        session.onPointerEvent({
          kind: "dblclick",
          world,
          rawWorld: world,
          screen,
          button: 0,
          buttons: 0,
          pointerType: "mouse",
          shiftKey: e.shiftKey,
          altKey: e.altKey,
          metaKey: e.metaKey,
          ctrlKey: e.ctrlKey,
        });
        requestDraw();
        return;
      }

      const rect = canvasEl.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;
      const screen = toVector2(x, y);
      const world = screenToWorld(screen);

      const hitId = findHitElement(world);
      if (hitId) {
        const next = [hitId];
        selectedRef.current = next;
        onSelectRef.current?.(next);
        onOpenEditorRef.current?.(hitId);
      }
      requestDraw();
    }

    function handleWheel(event: Event) {
      const e = event as WheelEvent;
      const canvasRect = canvasEl.getBoundingClientRect();
      const x = e.clientX - canvasRect.left;
      const y = e.clientY - canvasRect.top;
      if (x < 0 || y < 0 || x > canvasRect.width || y > canvasRect.height) return;

      e.preventDefault();

      const w = canvasEl.clientWidth;
      const h = canvasEl.clientHeight;
      const camera = cameraRef.current;
      const nextScale = wheelNavigationScale(camera.scale, e.deltaY, e.deltaMode, h, minScaleRef.current, maxScaleRef.current);
      const next = zoomNavigation({ center: { x: camera.cx, y: camera.cz }, scale: camera.scale }, nextScale, { x, y }, { width: w, height: h }, displayRotationDegreesRef.current);
      camera.scale = next.scale;
      camera.cx = next.center.x;
      camera.cz = next.center.y;
      requestDraw();
    }

    function handleContextMenu(event: Event) {
      (event as MouseEvent).preventDefault();
    }

    function handleDragOver(event: Event) {
      const handler = onDropFilesRef.current;
      if (!handler) return;
      const e = event as DragEvent;
      if (!e.dataTransfer) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
    }

    function handleDrop(event: Event) {
      const handler = onDropFilesRef.current;
      if (!handler) return;
      const e = event as DragEvent;
      if (!e.dataTransfer) return;

      const files = e.dataTransfer.files ? Array.from(e.dataTransfer.files) : [];
      if (files.length === 0) return;

      e.preventDefault();

      const rect = canvasEl.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;
      const screen = toVector2(x, y);
      const worldRaw = screenToWorld(screen);
      const shouldSnap = toolSnapToGridRef.current && !e.altKey;
      const world = shouldSnap ? snapPoint(worldRaw, SNAP_STEP) : worldRaw;
      const viewport = makeViewportContext();

      handler({ files, world, screen, viewport });
      requestDraw();
    }

    function handleKeyDown(e: KeyboardEvent) {
      if (!enableKeyboardShortcutsRef.current) return;
      const target = e.target as HTMLElement | null;
      const tag = target?.tagName?.toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select" || target?.isContentEditable) return;

      const handler = toolSessionRef.current?.onKeyDown;
      if (handler) {
        handler(e);
        requestDraw();
        if (e.defaultPrevented) return;
      }

      const meta = e.metaKey || e.ctrlKey;
      if (meta && !e.altKey) {
        const key = e.key.toLowerCase();
        if (key === "z") {
          e.preventDefault();
          if (e.shiftKey) onRedoRef.current?.();
          else onUndoRef.current?.();
          requestDraw();
          return;
        }
        if (key === "y") {
          e.preventDefault();
          onRedoRef.current?.();
          requestDraw();
          return;
        }
        if (key === "a" && interactionModeRef.current === "select") {
          e.preventDefault();
          const ids = elementsRef.current.map((el) => el.id);
          selectedRef.current = ids;
          onSelectRef.current?.(ids);
          requestDraw();
          return;
        }
      }

      if (e.key === " ") {
        e.preventDefault();
        spacePressedRef.current = true;
        requestDraw();
      }

      const selectedIds = selectedRef.current;
      if (selectedIds.length > 0) {
        if ((e.key === "Delete" || e.key === "Backspace") && removeElementRef.current) {
          e.preventDefault();
          onBeginUndoGroupRef.current?.();
          for (const id of selectedIds) removeElementRef.current(id);
          onEndUndoGroupRef.current?.();
          selectedRef.current = [];
          onSelectRef.current?.([]);
          requestDraw();
          return;
        }

        const step = (e.shiftKey ? 10 : 1) * SNAP_STEP;
        let delta: PlanePoint | null = null;
        if (e.key === "ArrowLeft") delta = toPlanePoint(-step, 0);
        if (e.key === "ArrowRight") delta = toPlanePoint(step, 0);
        if (e.key === "ArrowUp") delta = toPlanePoint(0, -step);
        if (e.key === "ArrowDown") delta = toPlanePoint(0, step);
        if (delta && updateElementRef.current) {
          e.preventDefault();
          onBeginUndoGroupRef.current?.();
          for (const id of selectedIds) {
            if (hiddenElementIdsRef.current.has(id) || lockedElementIdsRef.current.has(id)) continue;
            const el = elementsRef.current.find((it) => it.id === id) ?? null;
            if (!el) continue;
            updateElementRef.current(id, translateElement(el, delta));
          }
          onEndUndoGroupRef.current?.();
          requestDraw();
          return;
        }

	        if (updateElementRef.current) {
	          const lower = e.key.toLowerCase();
	          if (lower === "q" || lower === "e") {
	            e.preventDefault();

	            const sign = lower === "q" ? -1 : 1;
	            const stepDeg = e.shiftKey ? 5 : 15;
	            const deltaRad = (sign * stepDeg * Math.PI) / 180;

	            const rotatable: Array<{ id: string; el: CompositionElement }> = [];
	            for (const id of selectedIds) {
	              if (hiddenElementIdsRef.current.has(id) || lockedElementIdsRef.current.has(id)) continue;
	              const el = elementsRef.current.find((it) => it.id === id) ?? null;
	              if (!el) continue;
	              rotatable.push({ id, el });
	            }
	            if (rotatable.length === 0) return;

	            const pivot =
	              rotatable.length === 1
	                ? toPlanePoint(rotatable[0].el.position.x, rotatable[0].el.position.z)
	                : getSelectionPivotWorld(rotatable.map((it) => it.el)) ??
	                  toPlanePoint(rotatable[0].el.position.x, rotatable[0].el.position.z);

	            onBeginUndoGroupRef.current?.();
	            for (const { id, el } of rotatable) {
	              updateElementRef.current(id, buildRotationPatch(el, pivot, deltaRad));
	            }
	            onEndUndoGroupRef.current?.();
	            requestDraw();
	            return;
	          }
	        }
      }
    }

    function handleKeyUp(e: KeyboardEvent) {
      if (!enableKeyboardShortcutsRef.current) return;
      const target = e.target as HTMLElement | null;
      const tag = target?.tagName?.toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select" || target?.isContentEditable) return;

      if (e.key === " ") {
        e.preventDefault();
        spacePressedRef.current = false;
        requestDraw();
      }
    }

    canvasEl.addEventListener("pointerdown", handlePointerDown);
    canvasEl.addEventListener("pointermove", handlePointerMove);
    canvasEl.addEventListener("pointerup", handlePointerUp);
    canvasEl.addEventListener("pointercancel", handlePointerCancel);
    canvasEl.addEventListener("dblclick", handleDoubleClick);
    canvasEl.addEventListener("wheel", handleWheel, { passive: false });
    canvasEl.addEventListener("dragover", handleDragOver);
    canvasEl.addEventListener("drop", handleDrop);
    canvasEl.addEventListener("contextmenu", handleContextMenu);
    canvasEl.addEventListener("toposync:invalidate", requestDraw as unknown as EventListener);
    window.addEventListener("toposync:invalidate", requestDraw as unknown as EventListener);
    window.addEventListener("keydown", handleKeyDown);
    window.addEventListener("keyup", handleKeyUp);

    return () => {
      canvasEl.removeEventListener("pointerdown", handlePointerDown);
      canvasEl.removeEventListener("pointermove", handlePointerMove);
      canvasEl.removeEventListener("pointerup", handlePointerUp);
      canvasEl.removeEventListener("pointercancel", handlePointerCancel);
      canvasEl.removeEventListener("dblclick", handleDoubleClick);
      canvasEl.removeEventListener("wheel", handleWheel);
      canvasEl.removeEventListener("dragover", handleDragOver);
      canvasEl.removeEventListener("drop", handleDrop);
      canvasEl.removeEventListener("contextmenu", handleContextMenu);
      canvasEl.removeEventListener("toposync:invalidate", requestDraw as unknown as EventListener);
      window.removeEventListener("toposync:invalidate", requestDraw as unknown as EventListener);
      window.removeEventListener("keydown", handleKeyDown);
      window.removeEventListener("keyup", handleKeyUp);
      ro.disconnect();
      if (raf) cancelAnimationFrame(raf);
      if (dragRaf) cancelAnimationFrame(dragRaf);
      if (rotateRaf) cancelAnimationFrame(rotateRaf);
      drawRef.current = null;
    };
  }, []);

  return <canvas className="viewportCanvas" ref={canvasRef} tabIndex={enableKeyboardShortcuts ? 0 : undefined}
    aria-label={t("core.ui.composition.drawing_area")} style={{ touchAction: "none" }} />;
}
