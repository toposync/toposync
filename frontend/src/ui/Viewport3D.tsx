import { fitCameraAngledOverview, initialOverviewBounds, updateOverviewDepth } from "../../shared/overview3d";
import React, { useEffect, useMemo, useRef, useState } from "react";
import { SpatialContext } from "./activity/SpatialActivity";
import { SpatialMarkers } from "./activity/SpatialMarkers";
import { useLivePositions } from "./automatic/LivePositions";
import { NotificationFraming } from "./notifications/notificationFraming";
import * as THREE from "three";
import { OrbitControls } from "three/examples/jsm/controls/OrbitControls.js";
import { CSS2DRenderer } from "three/examples/jsm/renderers/CSS2DRenderer.js";

import type {
  BoundsXZ,
  CompositionElement,
  Element3DInstance,
  ElementType,
  Notification,
  Notification3DOverlay,
  NotificationOverlayActions,
  NotificationRenderer,
  ViewSettings,
} from "@toposync/plugin-api";

import { DEFAULT_THEME_ID } from "../util/theme";
import { i18n } from "../util/i18n";

type ProjectionListener = (camera: THREE.PerspectiveCamera, width: number, height: number, boundsChanged: boolean) => void;

function SpatialMarkers3D({ listener, requestRender, tracked, focusables, overlay }: {
  overlay: React.MutableRefObject<Notification3DOverlay | null>;
  tracked: React.MutableRefObject<Map<string, Tracked>>;
  focusables: Array<{ id: string }>;
  listener: React.MutableRefObject<ProjectionListener | null>;
  requestRender: React.MutableRefObject<(() => void) | null>;
}) {
  const layer = React.useContext(SpatialContext);
  const enabled = Boolean(layer?.points.length);
  const [view, setView] = useState<{ matrix: THREE.Matrix4; width: number; height: number }>();
  const [moving, setMoving] = useState(false);
  useEffect(() => {
    if (!enabled) return;
    // Only commit a new layout when the camera settles. Keep thumbnails mounted
    // during the gesture, but never leave a clickable label at a stale position.
    const current = new THREE.Matrix4();
    const previous = new THREE.Matrix4();
    let timer: number | undefined;
    let lastWidth = 0, lastHeight = 0;
    function settle() {
      timer = undefined;
      setView({ matrix: previous.clone(), width: lastWidth, height: lastHeight });
      setMoving(false);
    }
    listener.current = (camera, width, height, boundsChanged) => {
      current.multiplyMatrices(camera.projectionMatrix, camera.matrixWorldInverse);
      const resized = width !== lastWidth || height !== lastHeight;
      // Ignore floating-point drift in frames requested by animated elements.
      const moved = current.elements.some((value, i) => Math.abs(value - previous.elements[i]) > 1e-8);
      if (!resized && !moved && !boundsChanged) return;
      previous.copy(current);
      lastWidth = width;
      lastHeight = height;
      if (timer === undefined && (resized || !moved)) {
        settle();
        return;
      }
      if (!moved && !resized) return;
      if (timer === undefined) setMoving(true);
      else window.clearTimeout(timer);
      timer = window.setTimeout(settle, 140);
    };
    requestRender.current?.();
    return () => {
      listener.current = null;
      window.clearTimeout(timer);
    };
  }, [enabled, listener, requestRender]);
  if (!enabled || !view) return null;
  const { width, height, matrix } = view;
  const pixel = new THREE.Vector3();
  const project = (point: CompositionElement["position"] & { elementId?: string }) => {
    // An extension may mount its model above the element's local origin.
    const anchor = point.elementId ? tracked.current.get(point.elementId)?.center ?? point : point;
    pixel.set(anchor.x, anchor.y, anchor.z).applyMatrix4(matrix);
    if (pixel.z < -1 || pixel.z > 1) return null;
    return { x: (pixel.x + 1) * width / 2, y: (1 - pixel.y) * height / 2 };
  };
  const controls = focusables.flatMap(({ id }) => {
    const center = tracked.current.get(id)?.center;
    const point = center && project(center);
    return point ? [{ screenX: point.x, screenY: point.y }] : [];
  });
  // Project long routes in short sections. The outer rectangle of a diagonal route
  // alone could reserve the entire centre of the scene even on a desktop.
  const bounds = overlay.current?.bounds?.();
  const obstacles = [];
  if (bounds) {
    const width = bounds.maxX - bounds.minX, depth = bounds.maxZ - bounds.minZ;
    const across = width >= depth;
    const sections = Math.max(1, Math.min(12, Math.ceil(Math.max(width, depth) / 2)));
    for (let i = 0; i < sections; i++) {
      const xs = across ? [i, i + 1].map(n => bounds.minX + width * n / sections) : [bounds.minX, bounds.maxX];
      const zs = across ? [bounds.minZ, bounds.maxZ] : [i, i + 1].map(n => bounds.minZ + depth * n / sections);
      const corners = xs.flatMap(x => zs.flatMap(z => [0, 0.8].flatMap(y => project({ x, y, z }) ?? [])));
      if (corners.length) obstacles.push({
        left: Math.min(...corners.map(p => p.x)) - 8, right: Math.max(...corners.map(p => p.x)) + 8,
        top: Math.min(...corners.map(p => p.y)) - 8, bottom: Math.max(...corners.map(p => p.y)) + 8,
      });
    }
  }
  return <SpatialMarkers moving={moving} width={width} height={height} controls={controls} obstacles={obstacles} project={project} />;
}

type Props = {
  elements: CompositionElement[];
  elementTypesById: Record<string, ElementType>;
  onElementActivated?: (elementId: string, intent?: "click" | "dblclick" | "longpress") => void;
  viewSettings: ViewSettings;
  compositionId?: string;
  initialViewBounds?: BoundsXZ;
  autoFrameNotification?: boolean;
  activeNotification?: Notification | null;
  activeNotificationRenderer?: NotificationRenderer | null;
  onOpenImage?: (args: { url: string; title?: string; subtitle?: string }) => void;
};

type CameraView = "area" | "all" | "notification" | "manual";

type Tracked = {
  type: string;
  center?: THREE.Vector3;
  instance: Element3DInstance;
  last: CompositionElement;
};

const ELEMENT_ID = "__toposyncElementId";
const ALLOW_PICK_WHEN_GHOST_WALLS = "__toposyncAllowPickWhenGhostWalls";
const FULL_WALL_HEIGHT = 2.7;
const FOCUS_HIGHLIGHT_COLOR = 0x3b82f6;
const GHOST_WALLS_MATERIAL_STATE_KEY = "__toposyncGhostWallsOriginal";
const MAX_INTERACTIVE_PIXEL_RATIO = 2;

function expandBoundsByVisibleObject(target: THREE.Box3, root: THREE.Object3D): boolean {
  let added = false;
  const temp = new THREE.Box3();

  const stack: THREE.Object3D[] = [root];
  while (stack.length > 0) {
    const node = stack.pop();
    if (!node || !node.visible) continue;

    for (const child of node.children) stack.push(child);

    const anyNode = node as any;

    if (anyNode.isInstancedMesh) {
      const instanced = anyNode as THREE.InstancedMesh;
      try {
        instanced.computeBoundingBox?.();
      } catch {
        // ignore
      }
      const bbox = instanced.boundingBox;
      if (!bbox) continue;
      temp.copy(bbox);
      temp.applyMatrix4(instanced.matrixWorld);
      if (temp.isEmpty()) continue;
      target.union(temp);
      added = true;
      continue;
    }

    const geometry = anyNode.geometry as THREE.BufferGeometry | undefined;
    if (!geometry) continue;
    if (geometry.boundingBox == null) geometry.computeBoundingBox();
    const bbox = geometry.boundingBox;
    if (!bbox) continue;

    temp.copy(bbox);
    temp.applyMatrix4(node.matrixWorld);
    if (temp.isEmpty()) continue;
    target.union(temp);
    added = true;
  }

  return added;
}

function computeTrackedBounds(tracked: Map<string, Tracked>): THREE.Box3 | null {
  const out = new THREE.Box3();
  out.makeEmpty();
  const bounds = new THREE.Box3();
  for (const entry of tracked.values()) {
    entry.instance.object.updateWorldMatrix(true, true);
    if (expandBoundsByVisibleObject(bounds.makeEmpty(), entry.instance.object)) {
      entry.center = bounds.getCenter(entry.center ?? new THREE.Vector3());
      out.union(bounds);
    } else entry.center = undefined;
  }
  return out.isEmpty() ? null : out;
}

function fitCameraTopDown(camera: THREE.PerspectiveCamera, controls: OrbitControls, bounds: THREE.Box3): void {
  const size = new THREE.Vector3();
  bounds.getSize(size);

  const center = new THREE.Vector3();
  bounds.getCenter(center);

  const target = new THREE.Vector3(center.x, 0, center.z);

  const halfWidth = Math.max(0.5, size.x / 2);
  const halfHeight = Math.max(0.5, size.z / 2);

  const vFov = THREE.MathUtils.degToRad(camera.fov);
  const hFov = 2 * Math.atan(Math.tan(vFov / 2) * camera.aspect);
  const distance = Math.max(halfHeight / Math.tan(vFov / 2), halfWidth / Math.tan(hFov / 2));

  const padding = 1.25;
  const height = distance * padding;
  const depthEpsilon = Math.max(0.01, height * 0.001);

  controls.target.copy(target);
  const cameraY = Math.max(target.y, bounds.max.y) + height;
  camera.position.set(target.x, cameraY, target.z + depthEpsilon);

  controls.maxDistance = Math.max(controls.maxDistance, height * 4);
  controls.minDistance = Math.min(controls.minDistance, Math.max(0.5, height * 0.05));
  controls.update();
}

function ghostWallOpacityForTheme(): number {
  if (typeof document === "undefined") return 0.08;
  const { dataset } = document.documentElement;
  const themeId = dataset.toposyncBaseTheme || dataset.toposyncTheme || DEFAULT_THEME_ID;
  return themeId === "topo-day" ? 0.1 : 0.08;
}

function applyGhostWalls(object: THREE.Object3D, enabled: boolean, opacity: number): void {
  object.traverse((node) => {
    const matRaw = (node as any).material as unknown;
    if (!matRaw) return;

    const mats = Array.isArray(matRaw) ? matRaw : [matRaw];
    for (const m of mats) {
      if (!m || !(m as any).isMaterial) continue;
      const mat = m as THREE.Material;
      const userData = (mat.userData ??= {});

      if (enabled) {
        if (!(GHOST_WALLS_MATERIAL_STATE_KEY in userData)) {
          (userData as any)[GHOST_WALLS_MATERIAL_STATE_KEY] = {
            opacity: (mat as any).opacity,
            transparent: mat.transparent,
            depthWrite: (mat as any).depthWrite,
          };
        }

        if (typeof (mat as any).opacity === "number") (mat as any).opacity = opacity;
        mat.transparent = true;
        if (typeof (mat as any).depthWrite === "boolean") (mat as any).depthWrite = false;
        mat.needsUpdate = true;
        continue;
      }

      const original = (userData as any)[GHOST_WALLS_MATERIAL_STATE_KEY];
      if (original && typeof original === "object") {
        if (typeof original.opacity === "number" && typeof (mat as any).opacity === "number") (mat as any).opacity = original.opacity;
        if (typeof original.transparent === "boolean") mat.transparent = original.transparent;
        if (typeof original.depthWrite === "boolean" && typeof (mat as any).depthWrite === "boolean")
          (mat as any).depthWrite = original.depthWrite;
        delete (userData as any)[GHOST_WALLS_MATERIAL_STATE_KEY];
        mat.needsUpdate = true;
      }
    }
  });
}

function applyPolygonOffsetUnits(object: THREE.Object3D, units: number): void {
  object.traverse((node) => {
    const matRaw = (node as any).material as unknown;
    if (!matRaw) return;

    const mats = Array.isArray(matRaw) ? matRaw : [matRaw];
    for (const m of mats) {
      if (!m || !(m as any).isMaterial) continue;
      const matAny = m as any;
      if (matAny.polygonOffset !== true) continue;
      if (typeof matAny.polygonOffsetUnits !== "number") continue;
      if (matAny.polygonOffsetUnits === units) continue;
      matAny.polygonOffsetUnits = units;
    }
  });
}

function findElementId(obj: THREE.Object3D): string | null {
  let cur: THREE.Object3D | null = obj;
  while (cur) {
    const value = (cur.userData as any)?.[ELEMENT_ID];
    if (typeof value === "string") return value;
    cur = cur.parent;
  }
  return null;
}

function elementsEqual(a: CompositionElement, b: CompositionElement): boolean {
  return (
    a.type === b.type &&
    a.name === b.name &&
    a.position.x === b.position.x &&
    a.position.y === b.position.y &&
    a.position.z === b.position.z &&
    a.rotation.x === b.rotation.x &&
    a.rotation.y === b.rotation.y &&
    a.rotation.z === b.rotation.z &&
    JSON.stringify(a.props) === JSON.stringify(b.props)
  );
}

export function Viewport3D({
  elements,
  elementTypesById,
  onElementActivated,
  viewSettings,
  compositionId,
  initialViewBounds,
  autoFrameNotification = true,
  activeNotification,
  activeNotificationRenderer,
  onOpenImage,
}: Props): React.ReactElement {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const rendererRef = useRef<THREE.WebGLRenderer | null>(null);
  const cameraRef = useRef<THREE.PerspectiveCamera | null>(null);
  const captureProjectionRef = useRef<ProjectionListener | null>(null);
  const sceneRef = useRef<THREE.Scene | null>(null);
  const controlsRef = useRef<OrbitControls | null>(null);
  const trackedRef = useRef<Map<string, Tracked>>(new Map());
  const notificationOverlayRef = useRef<Notification3DOverlay | null>(null);
  const notificationOverlayNotificationIdRef = useRef<string | null>(null);
  const notificationOverlayRendererIdRef = useRef<string | null>(null);
  const notificationOverlayCompositionIdRef = useRef<string | null>(null);
  const viewRef = useRef<ViewSettings>({
    wallHeightPreset: "high",
    wallHeight: FULL_WALL_HEIGHT,
    ghostWalls: false,
    graphicsQuality: "simplified",
  });
  const elementViewRef = useRef<ViewSettings>({
    wallHeightPreset: "high",
    wallHeight: FULL_WALL_HEIGHT,
    ghostWalls: false,
    graphicsQuality: "simplified",
  });
  const viewKeyRef = useRef<string>("");
  const onElementActivatedRef = useRef<Props["onElementActivated"]>(onElementActivated);
  const elementTypesByIdRef = useRef<Record<string, ElementType>>(elementTypesById);
  const activeNotificationRef = useRef<Notification | null>(activeNotification ?? null);
  const activeNotificationRendererRef = useRef<NotificationRenderer | null>(activeNotificationRenderer ?? null);
  const onOpenImageRef = useRef<Props["onOpenImage"]>(onOpenImage);
  const compositionIdRef = useRef<string | undefined>(compositionId);
  const notificationOverlayElementsRef = useRef<CompositionElement[] | null>(null);
  const lastElementsContextRef = useRef<CompositionElement[] | null>(null);
  const initialBounds = useMemo(() => initialOverviewBounds(initialViewBounds, viewSettings.wallHeight), [
    initialViewBounds?.minX, initialViewBounds?.maxX, initialViewBounds?.minZ, initialViewBounds?.maxZ, viewSettings.wallHeight,
  ]);
  const initialBoundsRef = useRef(initialBounds);
  const sceneBoundsRef = useRef<THREE.Box3 | null>(null);
  const sceneBoundsDirtyRef = useRef(true);
  const preparingScene = useRef(false);
  const autoFrameNotificationRef = useRef(autoFrameNotification);
  const [cameraView, setCameraView] = useState<CameraView>(initialBounds ? "area" : "all");
  const cameraViewRef = useRef(cameraView);
  const requestRenderRef = useRef<(() => void) | null>(null);
  const notificationFramingRef = useRef(new NotificationFraming());

  const [focusedElementId, setFocusedElementId] = useState<string | null>(null);
  const focusHelperRef = useRef<THREE.BoxHelper | null>(null);

  const raycaster = useMemo(() => new THREE.Raycaster(), []);
  const mouse = useMemo(() => new THREE.Vector2(), []);

  useEffect(() => {
    viewRef.current.wallHeightPreset = viewSettings.wallHeightPreset;
    viewRef.current.wallHeight = viewSettings.wallHeight;
    viewRef.current.ghostWalls = Boolean(viewSettings.ghostWalls);
    viewRef.current.graphicsQuality = viewSettings.graphicsQuality ?? "simplified";
    elementViewRef.current.wallHeightPreset = viewSettings.wallHeightPreset;
    elementViewRef.current.wallHeight =
      viewSettings.wallHeightPreset === "low" ? FULL_WALL_HEIGHT : viewSettings.wallHeight;
    elementViewRef.current.ghostWalls = Boolean(viewSettings.ghostWalls);
    elementViewRef.current.graphicsQuality = viewSettings.graphicsQuality ?? "simplified";
  }, [viewSettings.ghostWalls, viewSettings.graphicsQuality, viewSettings.wallHeight, viewSettings.wallHeightPreset]);

  useEffect(() => {
    onElementActivatedRef.current = onElementActivated;
  }, [onElementActivated]);

  useEffect(() => {
    elementTypesByIdRef.current = elementTypesById;
  }, [elementTypesById]);

  function selectView(next: CameraView): void {
    if (cameraViewRef.current === next) return;
    cameraViewRef.current = next;
    setCameraView(next);
  }

  function fitOverview(): void {
    const camera = cameraRef.current;
    const controls = controlsRef.current;
    const view = cameraViewRef.current;
    if (!camera || !controls || view === "manual") return;
    if (view === "notification") return frameNotification(true);
    const bounds = view === "area" ? initialBoundsRef.current : sceneBoundsRef.current;
    if (!bounds) return;
    fitCameraAngledOverview(camera, controls, bounds, sceneBoundsRef.current);
    requestRenderRef.current?.();
  }

  function frameNotification(force = false): void {
    if (!force && !autoFrameNotificationRef.current) return;
    const framing = notificationFramingRef.current;
    const notification = activeNotificationRef.current;
    framing.select(`${compositionIdRef.current ?? ""}:${notification?.id ?? ""}`);
    const evidenceBounds = notificationOverlayRef.current?.bounds?.();
    const camera = cameraRef.current;
    const controls = controlsRef.current;
    if (!notification || !camera || !controls || !evidenceBounds || !framing.canFit(force)) return;
    if (!Object.values(evidenceBounds).every(Number.isFinite)) return;
    const bounds = new THREE.Box3(
      new THREE.Vector3(evidenceBounds.minX - 0.8, 0, evidenceBounds.minZ - 0.8),
      new THREE.Vector3(evidenceBounds.maxX + 0.8, 1.2, evidenceBounds.maxZ + 0.8),
    );
    const contextBounds = sceneBoundsRef.current;
    if (!initialBoundsRef.current && contextBounds) bounds.union(contextBounds);
    fitCameraAngledOverview(camera, controls, bounds, contextBounds);
    framing.didFit();
    selectView("notification");
    requestRenderRef.current?.();
  }

  function syncNotificationOverlay(): void {
    const overlay = notificationOverlayRef.current;
    const scene = sceneRef.current;
    const renderer = rendererRef.current;
    const camera = cameraRef.current;
    if (!scene || !renderer || !camera) return;

    const notification = activeNotificationRef.current;
    notificationFramingRef.current.select(`${compositionIdRef.current ?? ""}:${notification?.id ?? ""}`);
    const rendererDef = activeNotificationRendererRef.current;
    const create3DOverlay = rendererDef?.create3DOverlay;
    const currentCompositionId = compositionIdRef.current ?? null;

    if (!notification || !rendererDef || !create3DOverlay) {
      if (overlay) {
        scene.remove(overlay.object);
        overlay.dispose?.();
        notificationOverlayRef.current = null;
        requestRenderRef.current?.();
      }
      notificationOverlayNotificationIdRef.current = null;
      notificationOverlayRendererIdRef.current = null;
      notificationOverlayCompositionIdRef.current = null;
      return;
    }

    const needsRecreate =
      !overlay ||
      notificationOverlayNotificationIdRef.current !== notification.id ||
      notificationOverlayRendererIdRef.current !== rendererDef.id ||
      notificationOverlayCompositionIdRef.current !== currentCompositionId ||
      notificationOverlayElementsRef.current !== elements;

    if (!needsRecreate) {
      overlay.update?.(notification);
      frameNotification();
      requestRenderRef.current?.();
      return;
    }

    if (overlay) {
      scene.remove(overlay.object);
      overlay.dispose?.();
      notificationOverlayRef.current = null;
      requestRenderRef.current?.();
    }

    const actions: NotificationOverlayActions = {
      openImage: (args) => onOpenImageRef.current?.(args),
    };

    try {
      const created = create3DOverlay(
        {
          THREE,
          scene,
          camera,
          renderer,
          view: viewRef.current,
          elements,
          compositionId: currentCompositionId ?? undefined,
          requestRender: () => { frameNotification(); requestRenderRef.current?.(); },
        },
        notification,
        actions,
      );
      if (!created) {
        notificationOverlayNotificationIdRef.current = null;
        notificationOverlayRendererIdRef.current = null;
        notificationOverlayCompositionIdRef.current = null;
        return;
      }
      scene.add(created.object);
      notificationOverlayRef.current = created;
      notificationOverlayNotificationIdRef.current = notification.id;
      notificationOverlayRendererIdRef.current = rendererDef.id;
      notificationOverlayCompositionIdRef.current = currentCompositionId;
      notificationOverlayElementsRef.current = elements;
      frameNotification();
      requestRenderRef.current?.();
    } catch (err) {
      console.warn("[notificationOverlay]", err);
      notificationOverlayNotificationIdRef.current = null;
      notificationOverlayRendererIdRef.current = null;
      notificationOverlayCompositionIdRef.current = null;
    }
  }

  useEffect(() => {
    const differentSpace = compositionIdRef.current !== compositionId;
    const previous = initialBoundsRef.current;
    compositionIdRef.current = compositionId;
    initialBoundsRef.current = initialBounds;
    if (differentSpace) {
      sceneBoundsRef.current = null;
      sceneBoundsDirtyRef.current = true;
      notificationFramingRef.current.reset();
      requestRenderRef.current?.();
    }
    const view = cameraViewRef.current;
    if (!differentSpace) {
      if (view === "notification") return;
      // A renderer arriving late must not replace a manual view.
      if (view === "manual" && !previous) return;
      if (previous && initialBounds && previous.min.x === initialBounds.min.x && previous.max.x === initialBounds.max.x &&
          previous.min.z === initialBounds.min.z && previous.max.z === initialBounds.max.z && view !== "area") return;
    }
    selectView(initialBounds ? "area" : "all");
    fitOverview();
  }, [compositionId, initialBounds]);

  useEffect(() => {
    // An implicit selection can later be opened explicitly without changing its id.
    if (autoFrameNotification && !autoFrameNotificationRef.current) notificationFramingRef.current.reset();
    if (cameraViewRef.current === "notification" && activeNotificationRef.current?.id !== activeNotification?.id) {
      selectView("manual");
    }
    autoFrameNotificationRef.current = autoFrameNotification;
    activeNotificationRef.current = activeNotification ?? null;
    activeNotificationRendererRef.current = activeNotificationRenderer ?? null;
    syncNotificationOverlay();
  }, [activeNotification, autoFrameNotification, activeNotificationRenderer, elements, compositionId]);

  useEffect(() => {
    onOpenImageRef.current = onOpenImage;
  }, [onOpenImage]);

  const focusables = useMemo(() => {
    const out: Array<{ id: string; x: number; z: number }> = [];
    for (const el of elements) {
      const def = elementTypesById[el.type];
      if (!def?.create3D) continue;
      if (def.layerGroup === "walls") continue;
      const interactive = Boolean(def.primaryAction || def.renderActionModal);
      if (!interactive) continue;
      out.push({ id: el.id, x: el.position.x, z: el.position.z });
    }
    out.sort((a, b) => a.z - b.z || a.x - b.x || a.id.localeCompare(b.id));
    return out;
  }, [elements, elementTypesById]);

  useEffect(() => {
    if (!focusedElementId) return;
    if (!focusables.some((f) => f.id === focusedElementId)) setFocusedElementId(null);
  }, [focusables, focusedElementId]);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const containerEl: HTMLDivElement = container;

    const renderer = new THREE.WebGLRenderer({ antialias: true, stencil: true, alpha: true });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, MAX_INTERACTIVE_PIXEL_RATIO));
    renderer.setClearColor(0x000000, 0);
    renderer.shadowMap.enabled = false;
    renderer.shadowMap.type = THREE.PCFShadowMap;
    renderer.domElement.style.display = "block";
    renderer.domElement.style.touchAction = "none";
    containerEl.appendChild(renderer.domElement);

    const labelRenderer = new CSS2DRenderer();
    labelRenderer.domElement.style.position = "absolute";
    labelRenderer.domElement.style.top = "0";
    labelRenderer.domElement.style.left = "0";
    labelRenderer.domElement.style.pointerEvents = "none";
    containerEl.appendChild(labelRenderer.domElement);

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(65, 1, 0.1, 200);
    camera.position.set(0, 1.6, 4.2);

    scene.add(new THREE.AmbientLight(0xffffff, 0.55));
    const dirLight = new THREE.DirectionalLight(0xffffff, 0.85);
    dirLight.position.set(2.2, 6, 3);
    scene.add(dirLight);

    const controls = new OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    // A long inertia tail would also delay the return of the capture controls.
    controls.dampingFactor = 0.2;
    controls.rotateSpeed = 0.7;
    controls.zoomSpeed = 0.9;
    controls.panSpeed = 0.8;
    controls.target.set(0, 0.2, 0);
    controls.minDistance = 0.3;
    controls.maxDistance = 40;
    controls.maxPolarAngle = Math.PI / 2 - 0.02;
    controls.update();
    controlsRef.current = controls;

    let navigating = false;
    const handleControlsStart = () => { navigating = true; };
    const handleControlsChange = () => {
      if (navigating) {
        notificationFramingRef.current.interact();
        selectView("manual");
      }
      requestRenderRef.current?.();
    };
    const handleControlsEnd = () => { navigating = false; };
    controls.addEventListener("start", handleControlsStart);
    controls.addEventListener("change", handleControlsChange);
    controls.addEventListener("end", handleControlsEnd);

    let raf = 0;
    let needsRender = true;
    let lastFrameTs = 0;
    let lastSize = { width: 0, height: 0 };
    const depthScratch = new THREE.Vector3();

    function scheduleFrame() {
      if (raf || document.hidden) return;
      raf = requestAnimationFrame(frame);
    }

    function requestRender() {
      needsRender = true;
      scheduleFrame();
    }

    function tickInstance(label: string, tick: ((deltaSeconds: number) => boolean | void) | undefined, dt: number): boolean {
      if (!tick) return false;
      try {
        return tick(dt) === true;
      } catch (err) {
        console.warn(`[Viewport3D:${label}.tick]`, err);
        return false;
      }
    }

    function resize() {
      const w = containerEl.clientWidth;
      const h = containerEl.clientHeight;
      if (w === lastSize.width && h === lastSize.height) return;
      lastSize = { width: w, height: h };
      renderer.setSize(w, h);
      labelRenderer.setSize(w, h);
      camera.aspect = h > 0 && w > 0 ? w / h : 1;
      camera.updateProjectionMatrix();
      if (w && h) fitOverview();
      requestRender();
    }

    function frame(ts: number) {
      raf = 0;
      if (document.hidden || preparingScene.current) {
        lastFrameTs = 0;
        return;
      }

      const dt = lastFrameTs ? Math.min((ts - lastFrameTs) / 1000, 0.05) : 0;
      lastFrameTs = ts;

      const renderRequested = needsRender;
      needsRender = false;
      let shouldRender = renderRequested;
      let wantsNextFrame = false;

      for (const tracked of trackedRef.current.values()) {
        if (tickInstance(`element:${tracked.type}`, tracked.instance.tick, dt)) wantsNextFrame = true;
      }
      if (tickInstance("notificationOverlay", notificationOverlayRef.current?.tick, dt)) wantsNextFrame = true;

      // Renderer invalidations include models arriving after the first paint or after a gesture.
      // Camera motion needs only a depth update, never a traversal of the scene.
      const boundsChanged = sceneBoundsDirtyRef.current;
      if (boundsChanged) {
        sceneBoundsDirtyRef.current = false;
        const previous = sceneBoundsRef.current;
        const bounds = computeTrackedBounds(trackedRef.current);
        sceneBoundsRef.current = bounds;
        const view = cameraViewRef.current;
        if (bounds && !previous?.equals(bounds) && (view === "all" || (view === "notification" && !initialBoundsRef.current))) {
          fitOverview();
        }
      }

      const controlsChanged = controls.update();
      if (controlsChanged) {
        shouldRender = true;
        wantsNextFrame = true;
      }
      if (wantsNextFrame) shouldRender = true;

      if (shouldRender) {
        focusHelperRef.current?.update();
        updateOverviewDepth(camera, sceneBoundsRef.current, depthScratch, controls);
        renderer.render(scene, camera);
        labelRenderer.render(scene, camera);
        captureProjectionRef.current?.(camera, lastSize.width, lastSize.height, boundsChanged);
      }

      if (wantsNextFrame || needsRender) {
        scheduleFrame();
      } else {
        lastFrameTs = 0;
      }
    }

    requestRenderRef.current = requestRender;
    rendererRef.current = renderer;
    cameraRef.current = camera;
    sceneRef.current = scene;
    resize();
    syncNotificationOverlay();
    const ro = new ResizeObserver(resize);
    ro.observe(containerEl);

    const handleVisibilityChange = () => {
      if (!document.hidden) scheduleFrame();
      else lastFrameTs = 0;
    };
    const handleInvalidate = () => requestRender();
    const handleUserActivity = () => scheduleFrame();
    const activityListenerOptions: AddEventListenerOptions = { capture: true, passive: true };
    document.addEventListener("visibilitychange", handleVisibilityChange, { capture: true });
    window.addEventListener("toposync:invalidate", handleInvalidate as EventListener);
    window.addEventListener("pointerdown", handleUserActivity, activityListenerOptions);
    window.addEventListener("keydown", handleUserActivity, { capture: true });
    window.addEventListener("wheel", handleUserActivity, activityListenerOptions);
    window.addEventListener("touchstart", handleUserActivity, activityListenerOptions);
    window.addEventListener("focus", handleUserActivity, { capture: true });

    let downAt: { x: number; y: number } | null = null;
    let dragged = false;
    const DRAG_THRESHOLD_PX = 6;
    const LONG_PRESS_MS = 520;
    const DOUBLE_CLICK_MS = 320;

    let downElementId: string | null = null;
    let longPressTimer: number | null = null;
    let longPressFired = false;
    let pendingClick: { id: string; at: number; timer: number } | null = null;

    function pickElementId(clientX: number, clientY: number): string | null {
      const rect = renderer.domElement.getBoundingClientRect();
      mouse.x = ((clientX - rect.left) / rect.width) * 2 - 1;
      mouse.y = -(((clientY - rect.top) / rect.height) * 2 - 1);
      raycaster.setFromCamera(mouse, camera);

      const hits = raycaster.intersectObjects(scene.children, true);
      for (const hit of hits) {
        const id = findElementId(hit.object);
        if (!id) continue;
        if (viewRef.current.ghostWalls) {
          const tracked = trackedRef.current.get(id);
          const def = tracked ? elementTypesByIdRef.current[tracked.type] : null;
          if (def?.layerGroup === "walls") {
            const allowPick = (hit.object.userData as any)?.[ALLOW_PICK_WHEN_GHOST_WALLS] === true;
            if (!allowPick) continue;
          }
        }
        return id;
      }
      return null;
    }

    function tryHandleNotificationOverlay(clientX: number, clientY: number): boolean {
      const overlay = notificationOverlayRef.current;
      const notification = activeNotificationRef.current;
      if (!overlay || !notification) return false;

      const handler = overlay.onPointerEvent;
      if (!handler) return false;

      const rect = renderer.domElement.getBoundingClientRect();
      mouse.x = ((clientX - rect.left) / rect.width) * 2 - 1;
      mouse.y = -(((clientY - rect.top) / rect.height) * 2 - 1);
      raycaster.setFromCamera(mouse, camera);

      const hits = raycaster.intersectObject(overlay.object, true);
      if (hits.length === 0) return false;

      try {
        return Boolean(handler({ kind: "click", intersection: hits[0], notification }));
      } catch (err) {
        console.warn("[notificationOverlay.onPointerEvent]", err);
        return false;
      }
    }

    function cancelTap() {
      if (longPressTimer) window.clearTimeout(longPressTimer);
      longPressTimer = null;
      downAt = null;
    }

    function handlePointerDown(e: PointerEvent) {
      if (!e.isPrimary || e.button !== 0) {
        cancelTap();
        return;
      }
      containerEl.focus();
      downAt = { x: e.clientX, y: e.clientY };
      dragged = false;
      longPressFired = false;
      downElementId = onElementActivatedRef.current ? pickElementId(e.clientX, e.clientY) : null;

      if (longPressTimer) window.clearTimeout(longPressTimer);
      longPressTimer = null;

      if (onElementActivatedRef.current && downElementId && e.pointerType === "touch") {
        longPressTimer = window.setTimeout(() => {
          if (dragged) return;
          if (!downElementId) return;
          const handler = onElementActivatedRef.current;
          if (!handler) return;
          longPressFired = true;
          if (pendingClick) {
            window.clearTimeout(pendingClick.timer);
            pendingClick = null;
          }
          handler(downElementId, "longpress");
        }, LONG_PRESS_MS);
      }
    }

    function handlePointerMove(e: PointerEvent) {
      if (!downAt) return;
      const dx = e.clientX - downAt.x;
      const dy = e.clientY - downAt.y;
      if (dx * dx + dy * dy >= DRAG_THRESHOLD_PX * DRAG_THRESHOLD_PX) {
        dragged = true;
        if (longPressTimer) window.clearTimeout(longPressTimer);
        longPressTimer = null;
      }
    }

    function handlePointerUp(e: PointerEvent) {
      if (longPressTimer) window.clearTimeout(longPressTimer);
      longPressTimer = null;

      if (!downAt) return;
      const moved = Math.hypot(e.clientX - downAt.x, e.clientY - downAt.y);
      downAt = null;
      if (!e.isPrimary || dragged || moved >= DRAG_THRESHOLD_PX) return;
      const handler = onElementActivatedRef.current;
      if (!handler) {
        tryHandleNotificationOverlay(e.clientX, e.clientY);
        return;
      }
      if (longPressFired) return;

      if (tryHandleNotificationOverlay(e.clientX, e.clientY)) {
        if (pendingClick) window.clearTimeout(pendingClick.timer);
        pendingClick = null;
        return;
      }

      const id = pickElementId(e.clientX, e.clientY);
      if (!id) return;

      setFocusedElementId(id);

      const now = Date.now();

      if (pendingClick && pendingClick.id === id && now - pendingClick.at <= DOUBLE_CLICK_MS) {
        window.clearTimeout(pendingClick.timer);
        pendingClick = null;
        handler(id, "dblclick");
        return;
      }

      if (pendingClick && pendingClick.id !== id) {
        window.clearTimeout(pendingClick.timer);
        const prevId = pendingClick.id;
        pendingClick = null;
        handler(prevId, "click");
      }

      pendingClick = {
        id,
        at: now,
        timer: window.setTimeout(() => {
          if (!pendingClick || pendingClick.id !== id) return;
          pendingClick = null;
          handler(id, "click");
        }, DOUBLE_CLICK_MS),
      };
    }

    function handleContextMenu(e: MouseEvent) {
      e.preventDefault();
    }

    // The thumbnail layer sits beside the canvas and would otherwise swallow wheel zoom.
    function zoomThroughMarker(event: WheelEvent) {
      if (!(event.target instanceof Element) || !event.target.closest(".spatialCaptureMarker")) return;
      if (!renderer.domElement.dispatchEvent(new WheelEvent("wheel", event))) event.preventDefault();
    }
    containerEl.addEventListener("wheel", zoomThroughMarker, { passive: false });
    renderer.domElement.addEventListener("pointerdown", handlePointerDown);
    renderer.domElement.addEventListener("pointermove", handlePointerMove);
    renderer.domElement.addEventListener("pointerup", handlePointerUp);
    renderer.domElement.addEventListener("pointercancel", cancelTap);
    renderer.domElement.addEventListener("contextmenu", handleContextMenu);

    return () => {
      if (longPressTimer) window.clearTimeout(longPressTimer);
      longPressTimer = null;
      if (pendingClick) window.clearTimeout(pendingClick.timer);
      pendingClick = null;

      if (focusHelperRef.current) {
        scene.remove(focusHelperRef.current);
        focusHelperRef.current.geometry.dispose();
        const mat = focusHelperRef.current.material as unknown as THREE.Material | THREE.Material[];
        if (Array.isArray(mat)) mat.forEach((m) => m.dispose());
        else mat.dispose();
        focusHelperRef.current = null;
      }

      containerEl.removeEventListener("wheel", zoomThroughMarker);
      renderer.domElement.removeEventListener("pointerdown", handlePointerDown);
      renderer.domElement.removeEventListener("pointermove", handlePointerMove);
      renderer.domElement.removeEventListener("pointerup", handlePointerUp);
      renderer.domElement.removeEventListener("pointercancel", cancelTap);
      renderer.domElement.removeEventListener("contextmenu", handleContextMenu);
      document.removeEventListener("visibilitychange", handleVisibilityChange, { capture: true });
      window.removeEventListener("toposync:invalidate", handleInvalidate as EventListener);
      window.removeEventListener("pointerdown", handleUserActivity, activityListenerOptions);
      window.removeEventListener("keydown", handleUserActivity, { capture: true });
      window.removeEventListener("wheel", handleUserActivity, activityListenerOptions);
      window.removeEventListener("touchstart", handleUserActivity, activityListenerOptions);
      window.removeEventListener("focus", handleUserActivity, { capture: true });
      ro.disconnect();
      if (raf) cancelAnimationFrame(raf);

      controls.removeEventListener("start", handleControlsStart);
      controls.removeEventListener("change", handleControlsChange);
      controls.removeEventListener("end", handleControlsEnd);
      controls.dispose();
      controlsRef.current = null;
      notificationFramingRef.current.reset();
      sceneBoundsRef.current = null;
      sceneBoundsDirtyRef.current = true;

      if (notificationOverlayRef.current) {
        scene.remove(notificationOverlayRef.current.object);
        notificationOverlayRef.current.dispose?.();
        notificationOverlayRef.current = null;
      }

      for (const tracked of trackedRef.current.values()) tracked.instance.dispose?.();
      trackedRef.current.clear();

      renderer.dispose();
      containerEl.removeChild(renderer.domElement);
      containerEl.removeChild(labelRenderer.domElement);
      requestRenderRef.current = null;
      rendererRef.current = null;
      cameraRef.current = null;
      sceneRef.current = null;
    };
  }, [mouse, raycaster]);

  const livePositions = useLivePositions(compositionId);
  useEffect(() => {
    const scene = sceneRef.current;
    if (!scene || !livePositions.length) return;
    const geometry = new THREE.BufferGeometry().setFromPoints(
      livePositions.map(point => new THREE.Vector3(point.x, 0.08, point.z)),
    );
    const material = new THREE.PointsMaterial({ color: 0x087bca, size: 12, sizeAttenuation: false });
    const markers = new THREE.Points(geometry, material);
    scene.add(markers);
    requestRenderRef.current?.();
    return () => {
      scene.remove(markers);
      geometry.dispose();
      material.dispose();
      requestRenderRef.current?.();
    };
  }, [livePositions]);

  useEffect(() => {
    const scene = sceneRef.current;
    if (!scene) return;

    if (focusHelperRef.current) {
      scene.remove(focusHelperRef.current);
      focusHelperRef.current.geometry.dispose();
      const mat = focusHelperRef.current.material as unknown as THREE.Material | THREE.Material[];
      if (Array.isArray(mat)) mat.forEach((m) => m.dispose());
      else mat.dispose();
      focusHelperRef.current = null;
      requestRenderRef.current?.();
    }

    if (!focusedElementId) return;
    const tracked = trackedRef.current.get(focusedElementId);
    if (!tracked) return;

    const helper = new THREE.BoxHelper(tracked.instance.object, FOCUS_HIGHLIGHT_COLOR);
    const mat = helper.material as unknown as THREE.Material | THREE.Material[];
    if (Array.isArray(mat)) {
      for (const m of mat) {
        (m as any).depthTest = false;
        m.transparent = true;
      }
    } else {
      (mat as any).depthTest = false;
      mat.transparent = true;
    }
    helper.renderOrder = 9999;
    scene.add(helper);
    focusHelperRef.current = helper;
    requestRenderRef.current?.();
  }, [focusedElementId]);

  useEffect(() => {
    const scene = sceneRef.current;
    const renderer = rendererRef.current;
    const camera = cameraRef.current;
    if (!scene || !renderer || !camera) return;

    const viewKey = `${viewSettings.wallHeightPreset}:${viewSettings.wallHeight}:${Boolean(viewSettings.ghostWalls)}:${viewSettings.graphicsQuality ?? "simplified"}`;
    const viewChanged = viewKeyRef.current !== viewKey;
    viewKeyRef.current = viewKey;
    const elementsContextChanged = lastElementsContextRef.current !== elements;
    lastElementsContextRef.current = elements;
    const ghostWallsEnabled = Boolean(viewSettings.ghostWalls);
    const shadowsEnabled = ghostWallsEnabled;
    if (renderer.shadowMap.enabled !== shadowsEnabled) {
      renderer.shadowMap.enabled = shadowsEnabled;
      renderer.shadowMap.needsUpdate = true;
    }

    const tracked = trackedRef.current;
    const elementsById = new Map(elements.map((e) => [e.id, e]));
    const areaElements = elements.filter((e) => (elementTypesById[e.type]?.layerGroup ?? "") === "areas");
    const areaOrderById = new Map<string, number>();
    for (let i = 0; i < areaElements.length; i += 1) areaOrderById.set(areaElements[i].id, i);
    let changed = viewChanged;

    for (const [id, entry] of tracked.entries()) {
      const element = elementsById.get(id);
      const def = element ? elementTypesById[element.type] : null;
      if (!element || !def?.create3D) {
        scene.remove(entry.instance.object);
        entry.instance.dispose?.();
        tracked.delete(id);
        changed = true;
      }
    }

    const syncElement = (element: CompositionElement) => {
      const def = elementTypesById[element.type];
      if (!def?.create3D) return;

      const existing = tracked.get(element.id);
      if (!existing || existing.type !== element.type) {
        if (existing) {
          scene.remove(existing.instance.object);
          existing.instance.dispose?.();
          tracked.delete(element.id);
          changed = true;
        }

        const view = def.layerGroup === "walls" ? viewRef.current : elementViewRef.current;
        const instance = def.create3D(
          {
            THREE,
            scene,
            camera,
            renderer,
            view,
            elements,
            compositionId: compositionIdRef.current,
            requestRender: () => {
              sceneBoundsDirtyRef.current = true;
              requestRenderRef.current?.();
            },
          },
          element,
        );
        (instance.object.userData as any)[ELEMENT_ID] = element.id;
        scene.add(instance.object);
        if (def.layerGroup === "walls") applyGhostWalls(instance.object, ghostWallsEnabled, ghostWallOpacityForTheme());
        tracked.set(element.id, { type: element.type, instance, last: element });
        changed = true;
      }

      const entry = tracked.get(element.id);
      if (!entry) return;

      if (
        entry.instance.object.position.x !== element.position.x ||
        entry.instance.object.position.y !== element.position.y ||
        entry.instance.object.position.z !== element.position.z
      ) {
        entry.instance.object.position.set(element.position.x, element.position.y, element.position.z);
        changed = true;
      }
      if (
        entry.instance.object.rotation.x !== element.rotation.x ||
        entry.instance.object.rotation.y !== element.rotation.y ||
        entry.instance.object.rotation.z !== element.rotation.z
      ) {
        entry.instance.object.rotation.set(element.rotation.x, element.rotation.y, element.rotation.z);
        changed = true;
      }

      // create3D already receives the full context. Reapplying it here would
      // rebuild new geometry twice before its first frame.
      if (existing === entry && (viewChanged || elementsContextChanged || !elementsEqual(entry.last, element))) {
        entry.instance.update?.(element, { elements });
        entry.last = element;
        changed = true;
      }

      if (existing === entry && viewChanged && def.layerGroup === "walls") {
        applyGhostWalls(entry.instance.object, ghostWallsEnabled, ghostWallOpacityForTheme());
      }
      if (def.layerGroup === "areas") {
        const order = areaOrderById.get(element.id);
        if (typeof order === "number") {
          const stackIndex = areaElements.length - 1 - order;
          applyPolygonOffsetUnits(entry.instance.object, 1 + stackIndex);
        }
      }
    };

    // Yield between initial model creations, but present and frame the scene
    // only once. Subsequent changes to an interactive scene remain synchronous.
    const initial = tracked.size === 0 || preparingScene.current;
    let index = 0;
    let timer: number | undefined;
    const advance = () => {
      const deadline = performance.now() + 10;
      while (index < elements.length) {
        const element = elements[index++];
        try {
          syncElement(element);
        } catch (error) {
          // A faulty extension must not leave the rest of the scene waiting for a frame.
          console.warn(`[Viewport3D:${element.type}]`, error);
        }
        if (initial && index < elements.length && performance.now() >= deadline) {
          preparingScene.current = true;
          timer = window.setTimeout(advance, 0);
          return;
        }
      }
      preparingScene.current = false;
      if (changed || initial) {
        sceneBoundsDirtyRef.current = true;
        requestRenderRef.current?.();
      }
    };
    advance();
    return () => window.clearTimeout(timer);
  }, [
    elements,
    elementTypesById,
    viewSettings.ghostWalls,
    viewSettings.graphicsQuality,
    viewSettings.wallHeight,
    viewSettings.wallHeightPreset,
    compositionId,
  ]);

  function focusNext(delta: number) {
    if (focusables.length === 0) return;
    const idx = focusables.findIndex((f) => f.id === focusedElementId);
    const nextIdx = idx === -1 ? (delta >= 0 ? 0 : focusables.length - 1) : (idx + delta + focusables.length) % focusables.length;
    setFocusedElementId(focusables[nextIdx].id);
  }

  function focusDirection(direction: "left" | "right" | "up" | "down") {
    if (focusables.length === 0) return;
    const current = focusables.find((f) => f.id === focusedElementId) ?? focusables[0];

    let best: { id: string; score: number } | null = null;
    for (const cand of focusables) {
      if (cand.id === current.id) continue;
      const dx = cand.x - current.x;
      const dz = cand.z - current.z;
      const dist = Math.hypot(dx, dz);
      if (dist < 1e-6) continue;

      let parallel = 0;
      let perp = 0;
      if (direction === "right") {
        if (dx <= 1e-6) continue;
        parallel = dx;
        perp = Math.abs(dz);
      } else if (direction === "left") {
        if (dx >= -1e-6) continue;
        parallel = -dx;
        perp = Math.abs(dz);
      } else if (direction === "down") {
        if (dz <= 1e-6) continue;
        parallel = dz;
        perp = Math.abs(dx);
      } else {
        // up => negative Z
        if (dz >= -1e-6) continue;
        parallel = -dz;
        perp = Math.abs(dx);
      }

      const angle = Math.atan2(perp, parallel);
      const score = angle * 1000 + dist;
      if (!best || score < best.score) best = { id: cand.id, score };
    }

    if (best) setFocusedElementId(best.id);
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLDivElement>) {
    if (e.defaultPrevented || e.target !== e.currentTarget) return;
    if (e.key === "Escape") {
      if (focusedElementId) {
        e.preventDefault();
        setFocusedElementId(null);
      }
      return;
    }

    if (e.key === "Tab") {
      if (!focusedElementId) return;
      if (focusables.length === 0) return;
      e.preventDefault();
      focusNext(e.shiftKey ? -1 : 1);
      return;
    }

    if (e.key === "ArrowLeft") {
      if (focusables.length === 0) return;
      e.preventDefault();
      if (!focusedElementId) setFocusedElementId(focusables[0].id);
      else focusDirection("left");
      return;
    }
    if (e.key === "ArrowRight") {
      if (focusables.length === 0) return;
      e.preventDefault();
      if (!focusedElementId) setFocusedElementId(focusables[0].id);
      else focusDirection("right");
      return;
    }
    if (e.key === "ArrowUp") {
      if (focusables.length === 0) return;
      e.preventDefault();
      if (!focusedElementId) setFocusedElementId(focusables[0].id);
      else focusDirection("up");
      return;
    }
    if (e.key === "ArrowDown") {
      if (focusables.length === 0) return;
      e.preventDefault();
      if (!focusedElementId) setFocusedElementId(focusables[0].id);
      else focusDirection("down");
      return;
    }

    if (e.key === "Enter" || e.key === " ") {
      const handler = onElementActivatedRef.current;
      if (!handler || !focusedElementId) return;
      e.preventDefault();
      handler(focusedElementId, "click");
    }
  }

  return <div className="viewportRoot" ref={containerRef} tabIndex={0} onKeyDown={handleKeyDown}>
    <SpatialMarkers3D listener={captureProjectionRef} requestRender={requestRenderRef}
      tracked={trackedRef} focusables={focusables} overlay={notificationOverlayRef} />
    {onElementActivated && <button type="button" className="button viewportRecenter" onPointerDown={event => event.stopPropagation()}
      onClick={() => {
        notificationFramingRef.current.interact();
        selectView(initialBounds && cameraView !== "area" ? "area" : "all");
        fitOverview();
      }}>
      {i18n.t(!initialBounds ? "core.map.recenter" : cameraView === "area" ? "core.ui.initial_view.show_all" : "core.ui.initial_view.return")}
    </button>}
    {activeNotification ? <button type="button" className="notificationFrameButton"
      onPointerDown={event => event.stopPropagation()} onClick={() => frameNotification(true)}>
      {i18n.t("core.ui.notifications.frame_selection", {}, "Frame occurrence")}
    </button> : null}
  </div>;
}
