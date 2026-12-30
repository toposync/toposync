import { fitCameraAngledOverview, initialOverviewBounds, updateOverviewDepth } from "../../../../frontend/shared/overview3d";
import { useSpatialFraming, SpatialProjectionStatus } from "./spatialFraming";
import type { HostI18n } from "@toposync/plugin-api";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import * as THREE from "three";
import { OrbitControls } from "three/examples/jsm/controls/OrbitControls.js";
import { CSS2DObject, CSS2DRenderer } from "three/examples/jsm/renderers/CSS2DRenderer.js";

import type {
  CompositionElement,
  Element3DInstance,
  ElementType,
  Main2DMarker,
  Notification,
  Notification3DOverlay,
  NotificationOverlayActions,
  NotificationRenderer,
  RenderViewContext,
  ViewSettings,
} from "@toposync/plugin-api";

import { controlPointSetIntersectsAreaClip } from "./areaClip";
import { useProjectionSources } from "./useProjectionSources";
import { releaseProjection, reconcileProjections, type ProjectionEntry } from "./projectionEntries";
import { usePanoramaGroundLayer } from "./panoramaGroundLayer";
import { markerEntries, markerVideoStatus, type MarkerVideoStatus } from "./markers";
import { readSpatialVideoSettings, SPATIAL_VIDEO_RENDER_VIEW_ID } from "./spatialSettings";
import { SpatialVideoCompatibilityNotice } from "./SpatialVideoCompatibilityNotice";
import { textureFrameVersion } from "./streamTexture";

type TrackedElement = {
  type: string;
  instance: Element3DInstance;
  last: CompositionElement;
};

type StatusAdornment = {
  group: THREE.Group;
  ring: THREE.Mesh<THREE.TorusGeometry, THREE.MeshBasicMaterial>;
  glow: THREE.PointLight;
  statusKind: MarkerVideoStatus["kind"];
};

const ELEMENT_ID = "__toposyncSpatialVideoElementId";
const MAX_PIXEL_RATIO = 2;
const STATUS_ADORNMENT_ID = "__toposyncSpatialVideoStatusAdornment";

function expandBoundsByObject(target: THREE.Box3, root: THREE.Object3D, includeInvisible = false): boolean {
  let added = false;
  const temp = new THREE.Box3();
  const stack: THREE.Object3D[] = [root];

  while (stack.length > 0) {
    const node = stack.pop();
    if (!node || (!includeInvisible && !node.visible)) continue;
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
      temp.copy(bbox).applyMatrix4(instanced.matrixWorld);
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
    temp.copy(bbox).applyMatrix4(node.matrixWorld);
    if (temp.isEmpty()) continue;
    target.union(temp);
    added = true;
  }

  return added;
}

function computeSpatialBounds(
  tracked: Map<string, TrackedElement>, projections: Map<string, ProjectionEntry>, ground?: THREE.Object3D,
): THREE.Box3 | null {
  const out = new THREE.Box3();
  out.makeEmpty();
  let hasAny = false;

  for (const entry of tracked.values()) {
    entry.instance.object.updateWorldMatrix(true, true);
    if (expandBoundsByObject(out, entry.instance.object)) hasAny = true;
  }

  for (const entry of projections.values()) {
    entry.mesh.updateWorldMatrix(true, true);
    if (expandBoundsByObject(out, entry.mesh, true)) hasAny = true;
  }

  if (ground) {
    ground.updateWorldMatrix(true, true);
    if (expandBoundsByObject(out, ground)) hasAny = true;
  }
  return hasAny ? out : null;
}

function findElementId(obj: THREE.Object3D): string | null {
  let cur: THREE.Object3D | null = obj;
  while (cur) {
    const value = (cur.userData as Record<string, unknown> | undefined)?.[ELEMENT_ID];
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

function applyPolygonOffsetUnits(object: THREE.Object3D, units: number): void {
  object.traverse((node) => {
    const matRaw = (node as any).material as unknown;
    if (!matRaw) return;
    const materials = Array.isArray(matRaw) ? matRaw : [matRaw];
    for (const material of materials) {
      if (!material || !(material as any).isMaterial) continue;
      const mat = material as any;
      if (mat.polygonOffset !== true) continue;
      if (typeof mat.polygonOffsetUnits !== "number") continue;
      if (mat.polygonOffsetUnits === units) continue;
      mat.polygonOffsetUnits = units;
    }
  });
}

function createMarkerButton(args: {
  marker: Main2DMarker;
  status: MarkerVideoStatus | null;
  onClick: () => void;
}): HTMLButtonElement {
  const { marker, status, onClick } = args;
  const button = document.createElement("button");
  button.type = "button";
  button.className = [
    "main2dMarkerButton",
    "spatialVideo3dMarker",
    marker.className ?? "",
    marker.state === "on" ? "isOn" : "",
    marker.state === "off" ? "isOff" : "",
    marker.state === "unknown" ? "isUnknown" : "",
  ].filter(Boolean).join(" ");
  button.title = [marker.subtitle ? `${marker.title} · ${marker.subtitle}` : marker.title, status?.title].filter(Boolean).join(" · ");
  button.setAttribute("aria-label", marker.title);
  button.style.width = "32px";
  button.style.height = "32px";
  button.style.borderRadius = "999px";
  button.style.border = "1px solid rgba(226,232,240,0.5)";
  button.style.background = "rgba(15,23,42,0.72)";
  button.style.color = "rgba(226,232,240,0.92)";
  button.style.boxShadow = "0 8px 18px rgba(0,0,0,0.28)";
  button.style.pointerEvents = "auto";
  button.style.display = "grid";
  button.style.placeItems = "center";
  button.style.padding = "0";
  button.style.position = "relative";

  const icon = document.createElement("i");
  icon.className = `fa-solid fa-${marker.icon || "circle-dot"}`;
  icon.setAttribute("aria-hidden", "true");
  icon.style.fontSize = "14px";
  icon.style.lineHeight = "1";
  button.appendChild(icon);

  if (status) {
    const badge = document.createElement("span");
    badge.setAttribute("aria-hidden", "true");
    badge.style.position = "absolute";
    badge.style.right = "-4px";
    badge.style.bottom = "-4px";
    badge.style.width = "17px";
    badge.style.height = "17px";
    badge.style.borderRadius = "999px";
    badge.style.display = "grid";
    badge.style.placeItems = "center";
    badge.style.border = `1px solid ${status.border}`;
    badge.style.background = status.background;
    badge.style.color = status.color;
    badge.style.boxShadow = "0 6px 12px rgba(0,0,0,0.32)";

    const badgeIcon = document.createElement("i");
    badgeIcon.className = `fa-solid fa-${status.icon}`;
    badgeIcon.style.fontSize = status.kind === "loading" ? "10px" : "9px";
    if (status.kind === "loading") badgeIcon.style.animation = "spatialVideoMarkerSpin 0.9s linear infinite";
    badge.appendChild(badgeIcon);
    button.appendChild(badge);
  }

  button.addEventListener("pointerdown", (event) => event.stopPropagation());
  button.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    onClick();
  });
  return button;
}

function statusColor(status: MarkerVideoStatus): number {
  if (status.kind === "error") return 0xef4444;
  if (status.kind === "pose_warning" || status.kind === "unmatched") return 0xf59e0b;
  if (status.kind === "pose_notice") return 0x22d3ee;
  return 0x38bdf8;
}

function disposeStatusAdornment(adornment: StatusAdornment): void {
  adornment.group.parent?.remove(adornment.group);
  adornment.ring.geometry.dispose();
  adornment.ring.material.dispose();
  adornment.glow.dispose();
}

function viewForSpatial3D(viewSettings: ViewSettings): ViewSettings {
  return { ...viewSettings, ghostWalls: false };
}

export function SpatialVideo3DView({ i18n, onConfigureElement,
  elements,
  elementTypesById,
  compositionId,
  initialViewBounds,
  autoFrameNotification,
  viewSettings,
  activeNotification,
  activeNotificationRenderer,
  onElementActivated,
  onOpenImage,
}: RenderViewContext & { i18n: HostI18n }): React.ReactElement {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const rendererRef = useRef<THREE.WebGLRenderer | null>(null);
  const sceneRef = useRef<THREE.Scene | null>(null);
  const cameraRef = useRef<THREE.PerspectiveCamera | null>(null);
  const controlsRef = useRef<OrbitControls | null>(null);
  const projectionGroupRef = useRef<THREE.Group | null>(null);
  const markerGroupRef = useRef<THREE.Group | null>(null);
  const trackedRef = useRef<Map<string, TrackedElement>>(new Map());
  const projectionEntriesRef = useRef<Map<string, ProjectionEntry>>(new Map());
  const markerObjectsRef = useRef<CSS2DObject[]>([]);
  const statusAdornmentsRef = useRef<Map<string, StatusAdornment>>(new Map());
  const notificationOverlayRef = useRef<Notification3DOverlay | null>(null);
  const notificationOverlayNotificationIdRef = useRef<string | null>(null);
  const notificationOverlayRendererIdRef = useRef<string | null>(null);
  const notificationOverlayCompositionIdRef = useRef<string | null>(null);
  const notificationOverlayElementsRef = useRef<CompositionElement[] | null>(null);
  const activeNotificationRef = useRef<Notification | null>(activeNotification ?? null);
  const activeNotificationRendererRef = useRef<NotificationRenderer | null>(activeNotificationRenderer ?? null);
  const onOpenImageRef = useRef(onOpenImage);
  const renderViewSettingsRef = useRef<ViewSettings>(viewForSpatial3D(viewSettings));
  const lastElementsContextRef = useRef<CompositionElement[] | null>(null);
  const extent = useRef<THREE.Box3 | null>(null);
  const extentDirty = useRef(false);
  const compositionIdRef = useRef(compositionId);
  const onElementActivatedRef = useRef(onElementActivated);
  const elementTypesByIdRef = useRef(elementTypesById);
  const needsRenderRef = useRef(true);
  const [version, setVersion] = useState(0);

  const spatialSettings = useMemo(
    () => readSpatialVideoSettings(viewSettings.renderViewSettings?.[SPATIAL_VIDEO_RENDER_VIEW_ID]),
    [viewSettings.renderViewSettings],
  );
  const projectionStrategyId = spatialSettings.projectionStrategyId;
  const meshDensity = spatialSettings.meshDensity;
  const renderViewKey = `${viewSettings.wallHeightPreset}:${viewSettings.wallHeight}:${viewSettings.graphicsQuality ?? "simplified"}`;

  const bumpVersion = useCallback(() => setVersion((prev) => prev + 1), []);
  const requestRender = useCallback(() => {
    needsRenderRef.current = true;
  }, []);

  const geometryChanged = useCallback(() => {
    extentDirty.current = true;
    requestRender();
  }, [requestRender]);

  // React updates and asynchronous extension geometry invalidate the same scene.
  useEffect(requestRender);
  const evidence = notificationOverlayCompositionIdRef.current === compositionId &&
    notificationOverlayNotificationIdRef.current === activeNotification?.id
      ? notificationOverlayRef.current?.bounds?.() : null;
  const { frame, frameRef, interact, controls: framingControls } = useSpatialFraming(i18n,
    compositionId, initialViewBounds, autoFrameNotification === false ? undefined : activeNotification?.id, evidence);

  function syncNotificationOverlay(): void {
    const overlay = notificationOverlayRef.current;
    const scene = sceneRef.current;
    const renderer = rendererRef.current;
    const camera = cameraRef.current;
    if (!scene || !renderer || !camera) return;

    const notification = activeNotificationRef.current;
    const rendererDef = activeNotificationRendererRef.current;
    const create3DOverlay = rendererDef?.create3DOverlay;
    const currentCompositionId = compositionIdRef.current ?? null;

    if (!notification || !rendererDef || !create3DOverlay) {
      if (overlay) {
        scene.remove(overlay.object);
        overlay.dispose?.();
        notificationOverlayRef.current = null;
        bumpVersion();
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
      bumpVersion();
      return;
    }

    if (overlay) {
      scene.remove(overlay.object);
      overlay.dispose?.();
      notificationOverlayRef.current = null;
      bumpVersion();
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
          view: renderViewSettingsRef.current,
          elements,
          compositionId: currentCompositionId ?? undefined,
          requestRender: bumpVersion,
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
      bumpVersion();
    } catch (error) {
      console.warn("[spatial-video-3d:notificationOverlay]", error);
      notificationOverlayNotificationIdRef.current = null;
      notificationOverlayRendererIdRef.current = null;
      notificationOverlayCompositionIdRef.current = null;
    }
  }

  useEffect(() => {
    const next = viewForSpatial3D(viewSettings);
    renderViewSettingsRef.current.wallHeightPreset = next.wallHeightPreset;
    renderViewSettingsRef.current.wallHeight = next.wallHeight;
    renderViewSettingsRef.current.ghostWalls = next.ghostWalls;
    renderViewSettingsRef.current.graphicsQuality = next.graphicsQuality;
  }, [viewSettings.ghostWalls, viewSettings.graphicsQuality, viewSettings.wallHeight, viewSettings.wallHeightPreset]);

  const fitContentIfAllowed = useCallback((force = false) => {
    const camera = cameraRef.current;
    const controls = controlsRef.current;
    if (!camera || !controls) return;
    const bounds = computeSpatialBounds(trackedRef.current, projectionEntriesRef.current,
      sceneRef.current?.children.find(child => child.name === "saved-panorama-mappings"));
    const changed = bounds ? !extent.current?.equals(bounds) : !!extent.current;
    extent.current = bounds;
    extentDirty.current = false;
    const target = initialOverviewBounds(frameRef.current.bounds, renderViewSettingsRef.current.wallHeight) ?? bounds;
    if (!target) return;
    if (frameRef.current.mode !== "manual" && (force || (changed && !frameRef.current.bounds))) {
      fitCameraAngledOverview(camera, controls, target, bounds);
    } else if (force || changed) {
      updateOverviewDepth(camera, bounds, new THREE.Vector3(), controls);
    }
    requestRender();
  }, [frameRef, requestRender]);

  useEffect(() => {
    compositionIdRef.current = compositionId;
    syncNotificationOverlay();
  }, [compositionId]);

  useEffect(() => {
    if (frame.mode !== "manual") fitContentIfAllowed(true);
  }, [frame, fitContentIfAllowed, viewSettings.wallHeight]);

  useEffect(() => {
    onElementActivatedRef.current = onElementActivated;
  }, [onElementActivated]);

  useEffect(() => {
    activeNotificationRef.current = activeNotification ?? null;
    syncNotificationOverlay();
  }, [activeNotification]);

  useEffect(() => {
    activeNotificationRendererRef.current = activeNotificationRenderer ?? null;
    syncNotificationOverlay();
  }, [activeNotificationRenderer]);

  useEffect(() => {
    onOpenImageRef.current = onOpenImage;
  }, [onOpenImage]);

  useEffect(() => {
    elementTypesByIdRef.current = elementTypesById;
  }, [elementTypesById]);

  const { candidates, activePoses, unavailable, liveViewsLoading, liveViewsError } = useProjectionSources(
    { compositionId, elements, elementTypesById }, projectionEntriesRef,
  );

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;

    const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, stencil: true });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, MAX_PIXEL_RATIO));
    renderer.setClearColor(0x000000, 0);
    renderer.domElement.style.display = "block";
    renderer.domElement.style.width = "100%";
    renderer.domElement.style.height = "100%";
    renderer.domElement.style.touchAction = "none";
    container.appendChild(renderer.domElement);

    const labelRenderer = new CSS2DRenderer();
    labelRenderer.domElement.style.position = "absolute";
    labelRenderer.domElement.style.top = "0";
    labelRenderer.domElement.style.left = "0";
    labelRenderer.domElement.style.pointerEvents = "none";
    container.appendChild(labelRenderer.domElement);

    const scene = new THREE.Scene();
    const projectionGroup = new THREE.Group();
    const markerGroup = new THREE.Group();
    scene.add(projectionGroup);
    scene.add(markerGroup);

    const camera = new THREE.PerspectiveCamera(65, 1, 0.1, 250);
    camera.position.set(0, 3.2, 5.5);
    scene.add(new THREE.AmbientLight(0xffffff, 0.58));
    const dirLight = new THREE.DirectionalLight(0xffffff, 0.84);
    dirLight.position.set(2.5, 6, 3.5);
    scene.add(dirLight);

    const controls = new OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.dampingFactor = 0.08;
    controls.rotateSpeed = 0.7;
    controls.zoomSpeed = 0.9;
    controls.panSpeed = 0.8;
    controls.target.set(0, 0.2, 0);
    controls.minDistance = 0.3;
    controls.maxDistance = 60;
    controls.maxPolarAngle = Math.PI / 2 - 0.02;
    controls.update();

    rendererRef.current = renderer;
    sceneRef.current = scene;
    cameraRef.current = camera;
    controlsRef.current = controls;
    projectionGroupRef.current = projectionGroup;
    markerGroupRef.current = markerGroup;
    syncNotificationOverlay();

    const scratch = new THREE.Vector3();
    let navigating = false;
    const handleControlsStart = () => { navigating = true; };
    const handleControlsEnd = () => { navigating = false; };
    const handleControlsChange = () => {
      if (navigating) interact();
      updateOverviewDepth(camera, extent.current, scratch, controls);
      requestRender();
    };
    controls.addEventListener("start", handleControlsStart);
    controls.addEventListener("end", handleControlsEnd);
    controls.addEventListener("change", handleControlsChange);

    const resize = () => {
      const width = Math.max(1, container.clientWidth);
      const height = Math.max(1, container.clientHeight);
      renderer.setSize(width, height, false);
      labelRenderer.setSize(width, height);
      camera.aspect = width / height;
      camera.updateProjectionMatrix();
      fitContentIfAllowed(true);
      requestRender();
    };
    const observer = new ResizeObserver(resize);
    observer.observe(container);
    resize();

    const raycaster = new THREE.Raycaster();
    const mouse = new THREE.Vector2();
    let pointerDown: { x: number; y: number; id: string | null } | null = null;

    const pickElementId = (clientX: number, clientY: number): string | null => {
      const rect = renderer.domElement.getBoundingClientRect();
      mouse.x = ((clientX - rect.left) / Math.max(1, rect.width)) * 2 - 1;
      mouse.y = -(((clientY - rect.top) / Math.max(1, rect.height)) * 2 - 1);
      raycaster.setFromCamera(mouse, camera);
      const hits = raycaster.intersectObjects(scene.children, true);
      for (const hit of hits) {
        const id = findElementId(hit.object);
        if (id) return id;
      }
      return null;
    };

    const tryHandleNotificationOverlay = (clientX: number, clientY: number): boolean => {
      const overlay = notificationOverlayRef.current;
      const notification = activeNotificationRef.current;
      const handler = overlay?.onPointerEvent;
      if (!overlay || !notification || !handler) return false;

      const rect = renderer.domElement.getBoundingClientRect();
      mouse.x = ((clientX - rect.left) / Math.max(1, rect.width)) * 2 - 1;
      mouse.y = -(((clientY - rect.top) / Math.max(1, rect.height)) * 2 - 1);
      raycaster.setFromCamera(mouse, camera);

      const hits = raycaster.intersectObject(overlay.object, true);
      if (!hits.length) return false;
      try {
        return Boolean(handler({ kind: "click", intersection: hits[0], notification }));
      } catch (error) {
        console.warn("[spatial-video-3d:notificationOverlay.onPointerEvent]", error);
        return false;
      }
    };

    // CSS2D markers are siblings of the canvas. A second touch on either
    // surface disqualifies both a native marker click and a canvas pick.
    let markerTap = false;
    const cancelTap = () => { pointerDown = null; markerTap = false; };
    const handlePointerMove = (event: PointerEvent) => {
      if (pointerDown && Math.hypot(event.clientX - pointerDown.x, event.clientY - pointerDown.y) > 6) cancelTap();
    };
    const handlePointerDown = (event: PointerEvent) => {
      cancelTap();
      if (!event.isPrimary || event.button !== 0) return;
      pointerDown = {
        x: event.clientX,
        y: event.clientY,
        id: event.target === renderer.domElement && onElementActivatedRef.current ? pickElementId(event.clientX, event.clientY) : null,
      };
    };
    const handlePointerUp = (event: PointerEvent) => {
      const down = pointerDown;
      pointerDown = null;
      if (!down || !event.isPrimary) return;
      const dx = event.clientX - down.x;
      const dy = event.clientY - down.y;
      if (dx * dx + dy * dy > 36) return;
      if (event.target !== renderer.domElement) {
        markerTap = true;
        return;
      }
      if (tryHandleNotificationOverlay(event.clientX, event.clientY)) return;
      if (!down.id) return;
      const id = pickElementId(event.clientX, event.clientY);
      if (!id || id !== down.id) return;
      onElementActivatedRef.current?.(id, "click");
    };
    const guardMarker = (event: MouseEvent) => {
      if (event.detail && !markerTap && event.target instanceof Element && event.target.closest(".spatialVideo3dMarker")) {
        event.preventDefault();
        event.stopPropagation();
      }
    };
    const handleContextMenu = (event: MouseEvent) => event.preventDefault();
    container.addEventListener("click", guardMarker, true);
    container.addEventListener("pointerdown", handlePointerDown, true);
    container.addEventListener("pointerup", handlePointerUp, true);
    container.addEventListener("pointermove", handlePointerMove, true);
    container.addEventListener("pointercancel", cancelTap, true);
    renderer.domElement.addEventListener("contextmenu", handleContextMenu);

    let raf = 0;
    let lastFrameTs = 0;
    let lastExtentCheck = 0;
    const renderedTextures = new WeakMap<THREE.Texture, number | string>();
    const frame = (ts: number) => {
      raf = requestAnimationFrame(frame);
      if (document.hidden) {
        lastFrameTs = 0;
        return;
      }
      const dt = lastFrameTs ? Math.min((ts - lastFrameTs) / 1000, 0.05) : 0;
      lastFrameTs = ts;
      if (extentDirty.current && ts - lastExtentCheck >= 250) {
        lastExtentCheck = ts;
        fitContentIfAllowed();
      }
      let shouldRender = needsRenderRef.current;
      needsRenderRef.current = false;
      const pulse = 0.65 + 0.35 * Math.sin(ts * 0.006);
      for (const entry of trackedRef.current.values()) {
        try {
          if (entry.instance.tick?.(dt) === true) shouldRender = true;
        } catch (error) {
          console.warn(`[spatial-video-3d:element:${entry.type}.tick]`, error);
        }
      }
      for (const adornment of statusAdornmentsRef.current.values()) {
        if (adornment.statusKind === "loading") {
          shouldRender = true;
          const scale = 0.86 + pulse * 0.22;
          adornment.group.scale.setScalar(scale);
          adornment.ring.material.opacity = 0.48 + pulse * 0.32;
          adornment.glow.intensity = 0.25 + pulse * 0.45;
        } else {
          adornment.group.scale.setScalar(1);
          adornment.ring.material.opacity = adornment.statusKind === "error" ? 0.86 : 0.74;
          adornment.glow.intensity = adornment.statusKind === "error" ? 0.58 : 0.38;
        }
      }
      try {
        if (notificationOverlayRef.current?.tick?.(dt) === true) shouldRender = true;
      } catch (error) {
        console.warn("[spatial-video-3d:notificationOverlay.tick]", error);
      }
      for (const entry of projectionEntriesRef.current.values()) {
        const map = entry.material.map;
        if (!map || !entry.mesh.visible) continue;
        if (renderedTextures.get(map) !== textureFrameVersion(map)) shouldRender = true;
      }
      if (controls.update()) shouldRender = true;
      if (shouldRender || needsRenderRef.current) {
        renderer.render(scene, camera);
        labelRenderer.render(scene, camera);
        for (const entry of projectionEntriesRef.current.values()) {
          const map = entry.material.map;
          if (map && entry.mesh.visible) {
            renderedTextures.set(map, textureFrameVersion(map));
          }
        }
      }
    };
    window.addEventListener("toposync:invalidate", requestRender);
    document.addEventListener("visibilitychange", requestRender);
    raf = requestAnimationFrame(frame);

    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("toposync:invalidate", requestRender);
      document.removeEventListener("visibilitychange", requestRender);
      observer.disconnect();
      controls.removeEventListener("start", handleControlsStart);
      controls.removeEventListener("end", handleControlsEnd);
      controls.removeEventListener("change", handleControlsChange);
      controls.dispose();
      container.removeEventListener("pointerdown", handlePointerDown, true);
      container.removeEventListener("pointerup", handlePointerUp, true);
      container.removeEventListener("pointermove", handlePointerMove, true);
      container.removeEventListener("pointercancel", cancelTap, true);
      container.removeEventListener("click", guardMarker, true);
      renderer.domElement.removeEventListener("contextmenu", handleContextMenu);

      for (const label of markerObjectsRef.current) {
        markerGroup.remove(label);
        label.element.remove();
      }
      markerObjectsRef.current = [];

      for (const adornment of statusAdornmentsRef.current.values()) disposeStatusAdornment(adornment);
      statusAdornmentsRef.current.clear();

      for (const entry of projectionEntriesRef.current.values()) releaseProjection(entry);
      projectionEntriesRef.current.clear();

      for (const tracked of trackedRef.current.values()) {
        scene.remove(tracked.instance.object);
        tracked.instance.dispose?.();
      }
      trackedRef.current.clear();

      if (notificationOverlayRef.current) {
        scene.remove(notificationOverlayRef.current.object);
        notificationOverlayRef.current.dispose?.();
      }
      notificationOverlayRef.current = null;
      notificationOverlayNotificationIdRef.current = null;
      notificationOverlayRendererIdRef.current = null;
      notificationOverlayCompositionIdRef.current = null;

      renderer.dispose();
      container.removeChild(renderer.domElement);
      container.removeChild(labelRenderer.domElement);
      rendererRef.current = null;
      sceneRef.current = null;
      cameraRef.current = null;
      controlsRef.current = null;
      projectionGroupRef.current = null;
      markerGroupRef.current = null;
    };
  }, [fitContentIfAllowed, interact, requestRender]);

  const panoramaLayer = usePanoramaGroundLayer(sceneRef, elements, elementTypesById, geometryChanged);

  useEffect(() => {
    const scene = sceneRef.current;
    const camera = cameraRef.current;
    const renderer = rendererRef.current;
    if (!scene || !camera || !renderer) return;

    const tracked = trackedRef.current;
    const elementsById = new Map(elements.map((element) => [element.id, element]));
    const elementsContextChanged = lastElementsContextRef.current !== elements;
    lastElementsContextRef.current = elements;
    const areaElements = elements.filter((element) => (elementTypesById[element.type]?.layerGroup ?? "") === "areas");
    const areaOrderById = new Map<string, number>();
    for (let i = 0; i < areaElements.length; i += 1) areaOrderById.set(areaElements[i].id, i);

    for (const [id, entry] of tracked.entries()) {
      const element = elementsById.get(id);
      const def = element ? elementTypesById[element.type] : null;
      if (!element || !def?.create3D) {
        scene.remove(entry.instance.object);
        entry.instance.dispose?.();
        tracked.delete(id);
        const adornment = statusAdornmentsRef.current.get(id);
        if (adornment) {
          disposeStatusAdornment(adornment);
          statusAdornmentsRef.current.delete(id);
        }
      }
    }

    for (const element of elements) {
      const def = elementTypesById[element.type];
      if (!def?.create3D) continue;

      const existing = tracked.get(element.id);
      if (!existing || existing.type !== element.type) {
        if (existing) {
          scene.remove(existing.instance.object);
          existing.instance.dispose?.();
          tracked.delete(element.id);
        }

        try {
          const instance = def.create3D(
            {
              THREE,
              scene,
              camera,
              renderer,
              view: renderViewSettingsRef.current,
              elements,
              compositionId: compositionIdRef.current,
              requestRender: geometryChanged,
            },
            element,
          );
          (instance.object.userData as Record<string, unknown>)[ELEMENT_ID] = element.id;
          instance.object.position.set(element.position.x, element.position.y, element.position.z);
          instance.object.rotation.set(element.rotation.x, element.rotation.y, element.rotation.z);
          scene.add(instance.object);
          tracked.set(element.id, { type: element.type, instance, last: element });
        } catch (error) {
          console.warn(`[spatial-video-3d:create3D:${element.type}]`, error);
        }
      }

      const entry = tracked.get(element.id);
      if (!entry) continue;
      if (
        entry.instance.object.position.x !== element.position.x ||
        entry.instance.object.position.y !== element.position.y ||
        entry.instance.object.position.z !== element.position.z
      ) {
        entry.instance.object.position.set(element.position.x, element.position.y, element.position.z);
      }
      if (
        entry.instance.object.rotation.x !== element.rotation.x ||
        entry.instance.object.rotation.y !== element.rotation.y ||
        entry.instance.object.rotation.z !== element.rotation.z
      ) {
        entry.instance.object.rotation.set(element.rotation.x, element.rotation.y, element.rotation.z);
      }
      if (
        elementsContextChanged ||
        !elementsEqual(entry.last, element) ||
        (entry.instance.object.userData as Record<string, unknown>).__spatialViewKey !== renderViewKey
      ) {
        entry.instance.update?.(element, { elements });
        entry.last = element;
        (entry.instance.object.userData as Record<string, unknown>).__spatialViewKey = renderViewKey;
      }
      if (def.layerGroup === "areas") {
        const order = areaOrderById.get(element.id);
        if (typeof order === "number") {
          const stackIndex = areaElements.length - 1 - order;
          applyPolygonOffsetUnits(entry.instance.object, 1 + stackIndex);
        }
      }
    }

    syncNotificationOverlay();
    fitContentIfAllowed();
  }, [
    elements,
    elementTypesById,
    renderViewKey,
    geometryChanged,
    fitContentIfAllowed,
  ]);

  useEffect(() => {
    const group = projectionGroupRef.current;
    if (!group) return;
    reconcileProjections({
      group, entries: projectionEntriesRef.current, candidates, activePoses, projectionStrategyId, meshDensity,
      requestRender: bumpVersion, movingOpacity: 0.58, stillOpacity: 0.78, polygonOffsetUnits: -6,
    });
    fitContentIfAllowed();
    bumpVersion();
  }, [activePoses, bumpVersion, candidates, fitContentIfAllowed, meshDensity, projectionStrategyId]);

  const markerStatusByElementId = useMemo(() => {
    const out = new Map<string, MarkerVideoStatus>();
    for (const candidate of candidates) {
      const pose = activePoses.get(candidate.id);
      const snapshot = projectionEntriesRef.current.get(candidate.id)?.source.getSnapshot() ?? null;
      const areaClipWarning =
        candidate.areaClipWarning ||
        (candidate.areaClip && pose && !controlPointSetIntersectsAreaClip(pose.set, candidate.areaClip)
          ? "A área de recorte não cruza a pose atual da câmera."
          : null);
      const status = markerVideoStatus(snapshot, pose?.status, areaClipWarning);
      if (status) out.set(candidate.element.id, status);
    }
    return out;
  }, [activePoses, candidates, version]);

  const markers = useMemo(() => markerEntries(elements, elementTypesById), [elementTypesById, elements, version]);

  useEffect(() => {
    const group = markerGroupRef.current;
    if (!group) return;
    for (const label of markerObjectsRef.current) {
      group.remove(label);
      label.element.remove();
    }
    markerObjectsRef.current = [];

    const elementsById = new Map(elements.map((element) => [element.id, element]));
    for (const { elementId, marker } of markers) {
      const element = elementsById.get(elementId);
      if (element && elementTypesById[element.type]?.create3D) continue;
      const status = markerStatusByElementId.get(elementId) ?? null;
      const node = createMarkerButton({
        marker,
        status,
        onClick: () => onElementActivatedRef.current?.(elementId, "click"),
      });
      const label = new CSS2DObject(node);
      label.position.set(marker.x, (element?.position.y ?? 0) + 0.48, marker.z);
      markerObjectsRef.current.push(label);
      group.add(label);
    }

    return () => {
      for (const label of markerObjectsRef.current) {
        group.remove(label);
        label.element.remove();
      }
      markerObjectsRef.current = [];
    };
  }, [elementTypesById, elements, markerStatusByElementId, markers]);

  useEffect(() => {
    const scene = sceneRef.current;
    if (!scene) return;

    const expectedIds = new Set<string>();
    for (const [elementId, status] of markerStatusByElementId.entries()) {
      const tracked = trackedRef.current.get(elementId);
      if (!tracked) continue;
      expectedIds.add(elementId);

      const color = statusColor(status);
      let adornment = statusAdornmentsRef.current.get(elementId);
      if (!adornment) {
        const ringGeometry = new THREE.TorusGeometry(0.22, 0.012, 12, 48);
        const ringMaterial = new THREE.MeshBasicMaterial({
          color,
          transparent: true,
          opacity: status.kind === "loading" ? 0.64 : 0.82,
          depthTest: true,
          depthWrite: false,
          toneMapped: false,
        });
        const ring = new THREE.Mesh(ringGeometry, ringMaterial);
        ring.rotation.x = -Math.PI / 2;
        ring.renderOrder = 30;

        const glow = new THREE.PointLight(color, status.kind === "loading" ? 0.42 : 0.5, 1.4, 2);
        glow.position.set(0, 0.08, 0);

        const statusGroup = new THREE.Group();
        statusGroup.userData[STATUS_ADORNMENT_ID] = true;
        statusGroup.userData[ELEMENT_ID] = elementId;
        statusGroup.add(ring);
        statusGroup.add(glow);
        scene.add(statusGroup);

        adornment = { group: statusGroup, ring, glow, statusKind: status.kind };
        statusAdornmentsRef.current.set(elementId, adornment);
      } else if (adornment.statusKind !== status.kind) {
        adornment.statusKind = status.kind;
        adornment.ring.material.color.setHex(color);
        adornment.glow.color.setHex(color);
      }

      const bounds = new THREE.Box3();
      bounds.makeEmpty();
      tracked.instance.object.updateWorldMatrix(true, true);
      if (expandBoundsByObject(bounds, tracked.instance.object, true)) {
        const center = new THREE.Vector3();
        bounds.getCenter(center);
        adornment.group.position.set(center.x, bounds.max.y + 0.08, center.z);
      } else {
        adornment.group.position.set(tracked.last.position.x, tracked.last.position.y + 0.5, tracked.last.position.z);
      }
    }

    for (const [elementId, adornment] of statusAdornmentsRef.current.entries()) {
      if (expectedIds.has(elementId)) continue;
      disposeStatusAdornment(adornment);
      statusAdornmentsRef.current.delete(elementId);
    }
  }, [elements, markerStatusByElementId, version]);

  return (
    <div
      ref={containerRef}
      className="viewportRoot"
      style={{ position: "relative", overflow: "hidden", background: "var(--color-canvas2d-background)" }}
    >
      {framingControls}
      <SpatialProjectionStatus count={panoramaLayer.ready} i18n={i18n} />
      <SpatialVideoCompatibilityNotice
        loading={liveViewsLoading || panoramaLayer.loading}
        error={liveViewsError}
        issues={panoramaLayer.issues} unavailable={unavailable} i18n={i18n} onConfigure={onConfigureElement}
        hasCompatibleProjection={candidates.length > 0 || panoramaLayer.ready > 0}
      />
    </div>
  );
}
