export type Vector3 = { x: number; y: number; z: number };
export type Vector2 = { x: number; y: number };
export type PlanePoint = { x: number; z: number };

export type WallHeightPreset = "low" | "medium" | "high";

export type GraphicsQuality = "simplified" | "detailed";

export type ViewSettings = {
  wallHeightPreset: WallHeightPreset;
  wallHeight: number;
  ghostWalls?: boolean;
  graphicsQuality?: GraphicsQuality;
  renderViewSettings?: Record<string, Record<string, unknown>>;
};

export type Locale = "en" | "pt-BR";

export type LocalizedString =
  | string
  | {
      key: string;
      params?: Record<string, unknown>;
      fallback?: string;
    };

export type TranslationBundle = Partial<Record<Locale, Record<string, string>>>;

export type HostI18n = {
  getLocale: () => Locale;
  setLocale: (locale: Locale) => void;
  t: (key: string, params?: Record<string, unknown>, fallback?: string) => string;
  registerTranslations: (bundle: TranslationBundle) => void;
  subscribe: (listener: () => void) => () => void;
  useI18n: () => {
    locale: Locale;
    t: (key: string, params?: Record<string, unknown>, fallback?: string) => string;
    setLocale: (locale: Locale) => void;
  };
};

export type CompositionElement = {
  id: string;
  type: string;
  name: string;
  position: Vector3;
  rotation: Vector3;
  props: Record<string, unknown>;
};

export type CompositionElementPatch = Partial<Omit<CompositionElement, "position" | "rotation" | "props">> & {
  position?: Partial<Vector3>;
  rotation?: Partial<Vector3>;
  props?: Record<string, unknown>;
};

/** Source publication/capture provenance; media timestamps are not Unix clocks. */
export type NotificationCaptureEvidence = {
  capture_instance: string;
  generation: number;
  sequence: number;
  published_at: number;
  physical_timestamp_verified?: boolean;
  [key: string]: unknown;
};

/** In-memory selected-detail image only. Never persist or merge into notification lists. */
export type NotificationEphemeralImage = {
  schemaVersion: 1;
  packetId: string;
  parentPacketId: string | null;
  cameraId: string;
  sourceStreamId: string;
  artifactName: string;
  mediaTimestamp: number;
  captureEvidence: NotificationCaptureEvidence;
  imageGeometry: {
    image_size: [number, number];
    source_size: [number, number];
    to_source: [[number, number, number], [number, number, number], [number, number, number]];
    capture_evidence: NotificationCaptureEvidence;
    [key: string]: unknown;
  };
  width: number;
  height: number;
  mimeType: "image/jpeg" | "image/png" | "image/webp";
  dataBase64: string;
  /** Unix milliseconds, at most 750 ms after original source publication. */
  expiresAt: number;
};

export type Notification = {
  id: string;
  type: string;
  title: string;
  description?: string;
  imageUrl?: string;
  createdAt?: string;
  updatedAt?: string;
  priority?: "low" | "medium" | "high";
  payload?: unknown;
  ephemeralImage?: NotificationEphemeralImage;
};

export type NotificationOverlayActions = {
  openImage: (args: { url: string; title?: string; subtitle?: string }) => void;
};

export type NotificationOverlayPointerEvent = {
  kind: "click" | "dblclick" | "longpress";
  intersection: import("three").Intersection;
  notification: Notification;
};

export type Notification3DOverlay = {
  object: import("three").Object3D;
  /** Bounds of valid spatial evidence, excluding decorative marker geometry. */
  bounds?: () => { minX: number; maxX: number; minZ: number; maxZ: number } | null;
  /**
   * Called before a rendered frame. Return true while the overlay needs
   * continuous frames; return false when it can sleep until the host is
   * invalidated again. A void return is treated as a one-shot tick by hosts
   * that render on demand.
   */
  tick?: (deltaSeconds: number) => boolean | void;
  update?: (notification: Notification) => void;
  onPointerEvent?: (event: NotificationOverlayPointerEvent) => boolean | void;
  dispose?: () => void;
};

export type Notification2DPin = {
  /** Selected event image, using the same observation as the spatial anchor. */
  image?: { url: string; anchor: [number, number] };
  companions?: ReadonlyArray<{ x: number; z: number; image: { url: string; anchor: [number, number] } }>;
  /** World-space anchor coordinates. The pin tip lands here. */
  x: number;
  z: number;
  /** Optional history of past world positions. Drawn as a polyline beneath the pin. */
  trail?: ReadonlyArray<{ x: number; z: number }>;
  /** Independent subjects and continuous segments; never connect separate entries. */
  trails?: ReadonlyArray<ReadonlyArray<{ x: number; z: number }>>;
  /** Used by the host to tint the pin (cyan/medium by default, red/high, gray/low). */
  priority?: "low" | "medium" | "high";
  /** When true the host dims the pin to indicate the notification was closed. */
  closed?: boolean;
};

export type Notification2DContext = {
  /** Composition currently shown in the viewport. Renderers should return null when the pin
   * belongs to another composition. */
  compositionId?: string;
  /** Current displayed elements, including unsaved map edits. */
  elements?: CompositionElement[];
  /** Invalidate a cached pin after asynchronous changes such as evidence expiry. */
  requestRender?: () => void;
};

export type Notification2DOverlay = {
  /** Resolve the current pin. Called whenever the host needs to redraw — return null to hide. */
  pin: () => Notification2DPin | null;
  /** Called when the same notification arrives with new payload data (e.g. tracking updates). */
  update?: (notification: Notification) => void;
  dispose?: () => void;
};

export type NotificationRenderer = {
  id: string;
  type: string;
  render: (notification: Notification) => import("react").ReactNode;
  /** Optional selected-detail content. Only this surface receives ephemeral pixels. */
  renderDetails?: (notification: Notification) => import("react").ReactNode;
  create3DOverlay?: (
    ctx: Scene3DContext,
    notification: Notification,
    actions: NotificationOverlayActions,
  ) => Notification3DOverlay | null;
  create2DOverlay?: (
    ctx: Notification2DContext,
    notification: Notification,
    actions: NotificationOverlayActions,
  ) => Notification2DOverlay | null;
};

/** Adds authorized details without replacing a notification's image or overlays. */
export type NotificationDetailPanel = {
  /** Present a structured card summary; full details and original payload remain unchanged. */
  replacesRendererSummary?: boolean;
  id: string;
  supports: (notification: Notification) => boolean;
  render: (notification: Notification) => import("react").ReactNode;
  /** Adds details to an authorized occurrence opened without a notification. */
  renderOccurrence?: (occurrenceId: string) => import("react").ReactNode;
  /** Passive content only: the host card already owns its button. */
  renderSummary?: (notification: Notification) => import("react").ReactNode;
};

/** Context for a panel opened from a guided area setup. All identifiers refer to saved resources. */
export type FirstStepsContext = {
  areaName: string;
  cameraId?: string;
  sourceId?: string;
  onVideoConfirmed: (cameraId: string, sourceId: string) => void;
};

export type FirstStepsProvider = {
  hasDevices: (settings: Record<string, unknown>) => boolean;
  areaTool: string;
  areaType: string;
  placementTool: string;
  placementType: string;
  mappingAction: string;
  placement: (settings: Record<string, unknown>, cameraId: string, sourceId: string) =>
    { name: string; props: Record<string, unknown> } | null;
  matches: (element: CompositionElement, cameraId: string) => boolean;
  mappingSource: (element: CompositionElement) => string | undefined;
};

export type SettingsPanel = {
  /** Indicates whether an empty-state action should remain available after drawing. */
  hasDevices?: (settings: Record<string, unknown>) => boolean;
  firstSteps?: FirstStepsProvider;
  renderAutomaticPreparation?: (props: {
    issue: {code: string; severity: "error" | "warning"; operator: string; processing_server_id: string; model_id?: string};
    onRefresh: () => void;
  }) => import("react").ReactNode;
  /** Expose this self-persisting panel as a collection on the main screen. */
  standalone?: boolean;
  emptyCompositionAction?: "camera";
  /** Optional independent settings, saved by the extension outside the activity draft. */
  renderAutomaticSettings?: () => import("react").ReactNode;
  id: string;
  managesOwnPersistence?: boolean;
  pipelineAssistant?: boolean;
  name: LocalizedString;
  description?: LocalizedString;
  icon?: string;
  render: (args: {
    /** Transient navigation and view preferences isolated to this panel and signed-in account. */
    collectionSession?: Map<string, unknown>;
    i18n: HostI18n;
    api: HostApi;
    settings: Record<string, unknown>;
    updateSettings: (patch: Record<string, unknown>) => void;
    /** Confirmed version, separate from the panel's editable draft. */
    savedSettings?: Record<string, unknown>;
    saveRevision?: number;
    saving?: boolean;
    dirty?: boolean;
    saveSettings?: () => Promise<void>;
    discardSettings?: () => void;
    firstSteps?: FirstStepsContext;
  }) => import("react").ReactNode;
};

/** Read-only review of a graph owned by an extension; editing stays with the host. */
export type PipelineReviewPanel = {
  id: string;
  supports: (graph: unknown) => boolean;
  render: (graph: unknown) => import("react").ReactNode;
};

/** Evidence for prepared pixels; receipt time does not certify physical exposure. */
export type PipelineReferenceEvidence = {
  source_identity: string;
  preparation_revision: string;
  sample: { capture_instance: string; generation: number; sequence: number };
  observed_at: number;
  freshness_basis: "capture" | "receipt";
  historical_fallback: false;
  prepared_region: boolean;
};

export type PipelineReferenceFrame = { blob: Blob; evidence: PipelineReferenceEvidence; receipt: string };

export type PipelineReferenceCapture =
  | { available: true; capture: (signal?: AbortSignal) => Promise<PipelineReferenceFrame>;
      /** Optional upstream graph snapshot for isolated extension tests; never includes downstream destinations. */
      inputPipeline?: unknown }
  | { available: false; reason: "read_only" | "remote_execution" | "invalid_graph" | "no_camera_source" | "no_camera_selected" | "no_pipeline_name" };

/** Display metadata only. No connection URLs, credentials or editor state. */
export type PipelineCamera = {
  id: string;
  name: string;
  enabled?: boolean;
  control?: { type?: string };
  sources?: Array<{
    id: string;
    name?: string;
    enabled?: boolean;
    is_default?: boolean;
    kind?: string;
    role?: string;
    video?: { width?: number | null; height?: number | null };
  }>;
};

/** Editor integrations may supply additional UI controls via declaration merging. */
export interface PipelinePanelEditors {}

export type PipelinePanelMetric = {
  configKey: string;
  metricId: string;
  label: string;
  value: number;
};

export type PipelineOperatorPanel = {
  /** The custom panel edits all fields. Keep raw JSON available without repeating scalar controls. */
  hideScalarFields?: boolean;
  /** Optional shortcuts beside numeric fields in the generic advanced editor. */
  fieldMetrics?: Record<string, string>;
  id: string;
  operatorId: string;
  placement?: "replace" | "after";
  /** Optional setup for a recipe that explicitly adds this operator. */
  renderRecipePreparation?: (args: {
    cameraId?: string;
    compositionId?: string;
    onSelectCamera: (cameraId: string) => void;
  }) => import("react").ReactNode;
  renderSummary?: (config: Record<string, unknown>) => import("react").ReactNode;
  renderStatus?: (status: Record<string, unknown>) => import("react").ReactNode;
  render: (args: {
    i18n: HostI18n;
    operatorId: string;
    stepUid: string;
    nodeId: string;
    /** Execution host chosen by this pipeline; older hosts may omit this field. */
    processingServerId?: string;
    cameraId?: string;
    /** Optional host capability. Pending captures abort when this step or its inputs change. */
    referenceCapture?: PipelineReferenceCapture;
    config: Record<string, unknown>;
    showAdvanced: boolean;
    purpose?: "automatic" | "manual";
    cameras?: PipelineCamera[];
    editors?: PipelinePanelEditors;
    upstreamOperators?: readonly string[];
    downstreamOperators?: readonly string[];
    availableOperators?: readonly string[];
    openProcessingServers?: () => void;
    /** Only provided to editable manual steps. The host binds the current step. */
    insertStepAfter?: (operatorId: string, initialConfig?: Record<string, unknown>) => void;
    openTelemetry?: (metric: PipelinePanelMetric) => void;
    /** Apply a functional edit to the latest config without losing concurrent field updates. */
    editConfig?: (updater: (current: Record<string, unknown>) => Record<string, unknown>) => void;
    sources?: Array<{ camera_id: string; source_id: string; camera_name: string; source_name: string }>;
    observationCategories?: string[];
    observationCapability?: string;
    onValidityChange?: (valid: boolean) => void;
    updateConfig: (patch: Record<string, unknown>) => void;
    replaceConfig: (next: Record<string, unknown>) => void;
  }) => import("react").ReactNode;
};

export type ThemeDefinition = {
  id: string;
  name: LocalizedString;
  description?: LocalizedString;
  vars?: Record<string, string>;
  css?: string;
};

export type EmitEventResponse = {
  payload: unknown;
  result: any;
  prevented_default: boolean;
  stopped: boolean;
};

export type HostApi = {
  emitEvent: (eventName: string, payload: unknown, context?: Record<string, unknown>) => Promise<EmitEventResponse>;
  getDevice: (deviceId: string) => Promise<{ device_id: string; state: boolean }>;
  fetch: (input: string, init?: RequestInit) => Promise<Response>;
  resolveUrl: (url: string) => string;
};

export type Scene3DContext = {
  THREE: typeof import("three");
  scene: import("three").Scene;
  camera: import("three").Camera;
  renderer: import("three").WebGLRenderer;
  view: ViewSettings;
  elements: CompositionElement[];
  compositionId?: string;
  requestRender?: () => void;
};

export type Element3DInstance = {
  object: import("three").Object3D;
  /**
   * Called before a rendered frame. Return true while the element needs
   * continuous frames; return false when it can sleep until the host is
   * invalidated again. A void return is treated as a one-shot tick by hosts
   * that render on demand.
   */
  tick?: (deltaSeconds: number) => boolean | void;
  update?: (element: CompositionElement, ctx?: { elements: CompositionElement[] }) => void;
  dispose?: () => void;
};

export type ElementType = {
  type: string;
  name: LocalizedString;
  description?: LocalizedString;
  layerGroup?: string;
  /** Edit world-space props.vertices (open or polygon) or props.a and props.b (segment). */
  editorPath?: "open" | "polygon" | "segment";
  /** Maximum number of vertices the editor can insert through a midpoint handle. */
  maxEditorVertices?: number;
  placeable?: boolean;
  defaultProps?: Record<string, unknown>;
  primaryAction?: (args: {
    element: CompositionElement;
    api: HostApi;
    update: (patch: CompositionElementPatch) => void;
  }) => Promise<boolean> | boolean;
  create3D?: (ctx: Scene3DContext, element: CompositionElement) => Element3DInstance;
  render2D?: (args: {
    /** True on the editable composition canvas. Other map views can reuse this renderer. */
    editing?: boolean;
    /** True while this element is selected in the composition editor. */
    selected?: boolean;
    ctx: CanvasRenderingContext2D;
    element: CompositionElement;
    elements: CompositionElement[];
    viewport: Viewport2DContext;
  }) => void;
  /** Optional placement used as a capture source, never the position of a detected subject. */
  getCaptureCameraId?: (element: CompositionElement) => string | undefined;
  getMain2DBounds?: (element: CompositionElement) => BoundsXZ | null;
  renderMain2DVector?: (args: {
    element: CompositionElement;
    elements: CompositionElement[];
    ctx: Main2DVectorContext;
  }) => import("react").ReactNode;
  getMain2DMarker?: (args: { element: CompositionElement }) => Main2DMarker | null;
  subscribeMain2DState?: (args: { element: CompositionElement; invalidate: () => void }) => (() => void) | void;
  getMain2DEffectTargets?: (args: {
    element: CompositionElement;
    elements: CompositionElement[];
  }) => Main2DEffectTarget[];
  hitTest2D?: (args: { element: CompositionElement; world: PlanePoint; viewport: Viewport2DContext }) => boolean;
  rotate2D?: (args: { element: CompositionElement; pivot: PlanePoint; deltaRad: number }) => CompositionElementPatch;
  translate2D?: (args: { element: CompositionElement; delta: PlanePoint }) => CompositionElementPatch;
  renderActionModal?: (args: {
    element: CompositionElement;
    update: (patch: CompositionElementPatch) => void;
    close: () => void;
    api: HostApi;
  }) => import("react").ReactNode;
  renderEditorModal?: (args: {
    /** Composition owning the element, for contextual navigation and return. */
    compositionId?: string;
    /** Transient action selected by the extension when opening this editor. */
    initialAction?: string;
    onMappingConfirmed?: () => void | Promise<void>;
    element: CompositionElement;
    elements: CompositionElement[];
    elementTypesById: Record<string, ElementType>;
    update: (patch: CompositionElementPatch) => void;
    remove: () => void;
    close: () => void;
  }) => import("react").ReactNode;
};

export type Viewport2DContext = {
  canvas: HTMLCanvasElement;
  width: number;
  height: number;
  dpr: number;
  worldToScreen: (p: PlanePoint) => Vector2;
  screenToWorld: (p: Vector2) => PlanePoint;
  scale: number;
  /** Centre this view without changing its scale or display rotation. */
  centerOn?: (point: PlanePoint) => void;
};

export type BoundsXZ = {
  minX: number;
  maxX: number;
  minZ: number;
  maxZ: number;
};

export type Main2DVectorContext = {
  bounds: BoundsXZ;
  scale: number;
  themeId?: string;
};

export type Main2DMarkerState = "on" | "off" | "unknown" | "neutral";

export type Main2DMarker = {
  id?: string;
  elementId?: string;
  x: number;
  z: number;
  title: string;
  subtitle?: string;
  icon?: string;
  state?: Main2DMarkerState | null;
  /** Override whether this marker currently offers its element type's primary action. */
  hasPrimaryAction?: boolean;
  className?: string;
};

export type Main2DEffectBlendMode = "source-over" | "screen";

export type Main2DEffectTarget = {
  id: string;
  element: CompositionElement;
  baseElement?: CompositionElement;
  signature?: unknown;
  warmupSeconds?: number;
  hideNonLightRenderables?: boolean;
  blendMode?: Main2DEffectBlendMode;
  opacity?: number;
};

export type EditorToolPointerEvent = {
  kind: "down" | "move" | "up" | "cancel" | "dblclick";
  world: PlanePoint;
  rawWorld: PlanePoint;
  screen: Vector2;
  button: number;
  buttons: number;
  pointerType: string;
  shiftKey: boolean;
  altKey: boolean;
  metaKey: boolean;
  ctrlKey: boolean;
};

export type EditorFileContext = {
  /** Aborted when leaving this editor session, including a switch back to the same composition. */
  signal?: AbortSignal;
  /** Report a possible or confirmed upload without an attached element. Never include file data. */
  reportFileIssue?: (issue: "interrupted" | "unlinked") => void;
};

export type EditorToolContext = EditorFileContext & {
  i18n: HostI18n;
  /** Set only after a prepared tool has a valid resource. */
  resourceId?: string;
  /** Return to the picker if access or availability changed before placement. */
  onResourceUnavailable?: () => void;
  getElements: () => CompositionElement[];
  createElement: (
    typeId: string,
    init?: Partial<Omit<CompositionElement, "id" | "type">>,
  ) => string | null;
  updateElement: (elementId: string, patch: CompositionElementPatch) => void;
  removeElement: (elementId: string) => void;
  openEditor: (elementId: string) => void;
  closeEditor: () => void;
};

export type EditorToolSession = {
  shouldCapturePointer?: (event: EditorToolPointerEvent) => boolean;
  onPointerEvent?: (event: EditorToolPointerEvent) => void;
  onKeyDown?: (event: KeyboardEvent) => void;
  renderOverlay2D?: (args: { ctx: CanvasRenderingContext2D; viewport: Viewport2DContext }) => void;
  getCursor?: () => string;
  dispose?: () => void;
};

export type EditorFileDropEvent = {
  files: File[];
  world: PlanePoint;
  screen: Vector2;
  viewport: Viewport2DContext;
};

export type FileDropHandlerContext = EditorFileContext & {
  i18n: HostI18n;
  api: HostApi;
  compositionId?: string;
  elements: CompositionElement[];
  createElement: EditorToolContext["createElement"];
  openEditor: EditorToolContext["openEditor"];
};

export type FileDropHandler = {
  id: string;
  canHandle?: (event: EditorFileDropEvent) => boolean;
  /** Only false (including an awaited false) delegates to the next handler. Exceptions stop the drop. */
  handle: (ctx: FileDropHandlerContext, event: EditorFileDropEvent) => boolean | void | Promise<boolean | void>;
};

export type Viewport2DReplicaProps = {
  className?: string;
  style?: import("react").CSSProperties;
  session?: EditorToolSession | null;
  initialFit?: "content";
  /** Optional starting center in composition coordinates. */
  initialCenter?: PlanePoint;
  /** Pixels per meter used with initialCenter. */
  initialScale?: number;
  /** Initial visible span in metres on the shorter viewport axis; takes precedence over initialScale. */
  initialSpan?: number;
  interactionMode?: "navigate" | "select";
  minScale?: number;
  maxScale?: number;
  /** Presentation-only clockwise rotation. It never changes composition coordinates. */
  displayRotationDegrees?: 0 | 90 | 180 | 270;
};

/** A frame presented by the existing player, with local media provenance only. */
export type LiveViewFrame = {
  opticalSourceSize?: { width: number; height: number };
  contentRect?: { x: number; y: number; width: number; height: number };
  image: HTMLVideoElement | HTMLCanvasElement;
  width: number;
  height: number;
  epoch: string;
  sequence: number;
  mediaTime: number;
  presentedAt: number;
  timingBasis: "browser_presented_frame";
  cameraId?: string;
  sourceId?: string;
};

export type LiveViewPlayerProps = {
  sourceId?: string;
  /** Whether transport, decode and presented-frame delivery should be active. */
  active?: boolean;
  controls?: boolean;
  onFrame?: (frame: LiveViewFrame | null) => void;
  cameraId?: string;
  liveViewId?: string;
  context?: "thumbnail" | "large" | "fullscreen" | "pip" | "ptz" | "spatial_map";
  className?: string;
  style?: import("react").CSSProperties;
};

/** Allowlisted passive inspection. A complete snapshot replaces previous state. */
export type InspectionRaster = {
  index: number;
  width: number;
  height: number;
  sampling: "nearest_pixel_centres";
};

export type InspectionVisual = {
  layer: string;
  kind: "points" | "polyline" | "polygon" | "raster";
  points: Array<number[] | null>;
  connections: number[][];
  label: string | null;
  subject_id: string | null;
  local_id: string | null;
  segment_id: string | null;
  state: string | null;
  sample_sequences: number[];
  score: number | null;
  score_kind: string | null;
  raster: InspectionRaster | null;
  access_scope: string;
  properties: Record<string, string | number>;
  related_subject_ids: string[];
};

export type InspectionNode = {
  node_id: string;
  physical_node_id: string;
  received_from: { physical_node_id: string; producer_epoch: string } | null;
  operator: string;
  state: "waiting" | "received" | "started" | "analyzed" | "passed" | "filtered" | "emitted" | "delivered" | "dropped" | "error" | "expired" | "closed" | "completed";
  reason: string | null;
  sequence: number;
  producer_epoch: string;
  frame: Record<string, unknown> | null;
  detections: Array<{ box: number[]; label: string; score: number; score_kind: string }>;
  visuals: InspectionVisual[];
  geometry: Record<string, unknown> | null;
  motion: Record<string, number> | null;
  expires_at: number | null;
  image_available: boolean;
  image_sequence: number | null;
  received_count: number;
  produced_count: number;
  filtered_count: number;
  processing_ms: number | null;
  model_id: string | null;
};

export type InspectionDelivery = {
  physical_edge_id: string;
  producer_epoch: string;
  source_node_id: string;
  source_port: string;
  target_node_id: string;
  target_port: string;
  state: "accepted" | "received" | "dropped" | "timeout" | "canceled" | "expired";
  sequence: number;
  frame: Record<string, unknown> | null;
  expires_at: number | null;
  accepted_count: number;
  received_count: number;
  rejected_count: number;
};

export type InspectionSnapshot = {
  session: string;
  pipeline: string;
  revision: string;
  sequence: number;
  nodes: InspectionNode[];
  deliveries: InspectionDelivery[];
  dropped: number;
  alignment: "analyzed_frame_only";
  data_class: "diagnostic_private";
  access_scope: "owner";
  policy_revision: string | null;
  previous_sequence: number | null;
  gap: boolean;
};

export type NavigableViewportPoint = { x: number; y: number };
export type NavigableViewportBounds = NavigableViewportPoint & { width: number; height: number };
export type NavigableViewportState = { center: NavigableViewportPoint; scale: number; zoom: number };
export type NavigableViewportController = {
  fit: (bounds?: NavigableViewportBounds) => void;
  zoomBy: (factor: number) => void;
  centerOn: (point: NavigableViewportPoint) => void;
  contentToScreen: (point: NavigableViewportPoint) => NavigableViewportPoint;
  screenToContent: (point: NavigableViewportPoint) => NavigableViewportPoint;
};
/** A content plane in arbitrary units. Navigation never mutates the content. */
export type NavigableViewportProps = {
  contentSize: { width: number; height: number };
  contentKey?: string;
  initialBounds?: NavigableViewportBounds;
  minZoom?: number;
  maxZoom?: number;
  interactionMode?: "navigate" | "interact";
  controllerRef?: import("react").MutableRefObject<NavigableViewportController | null>;
  viewportRef?: import("react").Ref<HTMLDivElement>;
  className?: string;
  style?: import("react").CSSProperties;
  label: string;
  children: import("react").ReactNode | ((state: NavigableViewportState) => import("react").ReactNode);
  onViewChange?: (state: NavigableViewportState) => void;
  /** Cancel any in-progress editing gesture when navigation takes ownership. */
  onNavigationStart?: () => void;
  onContentClick?: (point: NavigableViewportPoint, event: import("react").PointerEvent<HTMLDivElement>) => void;
  onContentPointerMove?: (point: NavigableViewportPoint, event: import("react").PointerEvent<HTMLDivElement>) => void;
  /** Called first. preventDefault reserves a key for the consumer's tool. */
  onKeyDown?: (event: import("react").KeyboardEvent<HTMLDivElement>) => void;
  onPointerLeave?: () => void;
  onBlur?: () => void;
};

/** Decoder continuity, not certification of the physical camera pose. */
export type CameraSnapshotBinding = {
  camera_id: string;
  source_id: string;
  capture_instance: string;
  generation: number;
  width: number;
  height: number;
};

export type ImageMaskEditorProps = {
  wrapHorizontal?: boolean;
  open: boolean;
  imageUrl: string;
  title: string;
  strokes: { op: "paint" | "erase"; points01: [number, number][]; diameter01: number }[];
  onApply: (strokes: ImageMaskEditorProps["strokes"]) => void;
  onClose: () => void;
};

export type CameraRegionEditorProps = {
  open: boolean;
  cameraId: string;
  sourceId: string;
  values: { left: number; top: number; right: number; bottom: number };
  onChange: (values: CameraRegionEditorProps["values"]) => void;
  /** Null while loading, on missing evidence, or after changing the source. */
  onSnapshotBindingChange?: (binding: CameraSnapshotBinding | null) => void;
  onConfirm: (values: CameraRegionEditorProps["values"], binding: CameraSnapshotBinding) => void;
  onClose: () => void;
};

export type HostUi = {
  /** Shared editor session. Never switches space or replaces the pipeline draft. */
  useActiveComposition?: () => {
    id: string;
    name: string;
    elements: CompositionElement[];
    canEdit: boolean;
    pendingSave: boolean;
    saveFailed: boolean;
    retrySave: () => void;
    updateElementProps: (elementId: string, patch: Record<string, unknown>) => void;
  };
  ImageMaskEditor: import("react").ComponentType<ImageMaskEditorProps>;
  openNotificationHistory?: (selection: { id: string; value: string }, returnToNotification?: string) => void;
  /** Draw a region in percent on a snapshot of the explicitly selected source. */
  CameraRegionEditor?: (props: CameraRegionEditorProps) => import("react").ReactNode;
  NavigableViewport: (props: NavigableViewportProps) => import("react").ReactNode;
  Viewport2DReplica: (props: Viewport2DReplicaProps) => import("react").ReactNode;
  LiveViewPlayer?: (props: LiveViewPlayerProps) => import("react").ReactNode;
};

export type RenderViewContext = {
  /** Optional opening target in the composition's X/Z coordinates, before viewport padding. */
  initialViewBounds?: BoundsXZ;
  /** False when the current notification should be displayed without moving the camera. */
  autoFrameNotification?: boolean;
  onConfigureElement?: (elementId?: string, initialAction?: string) => void;
  compositionId: string;
  compositionName: string;
  elements: CompositionElement[];
  elementTypesById: Record<string, ElementType>;
  viewSettings: ViewSettings;
  activeNotification?: Notification | null;
  activeNotificationRenderer?: NotificationRenderer | null;
  /** Explicit camera origins for the selected alert. Omitted without a selection.
   * An empty map has no confirmed cameras. An empty set means no specific source. */
  notificationCameraSources?: ReadonlyMap<string, ReadonlySet<string>>;
  onClearNotification?: () => void;
  onElementActivated?: (elementId: string, intent?: "click" | "dblclick" | "longpress") => void;
  onOpenImage?: (args: { url: string; title?: string; subtitle?: string }) => void;
};

export type RenderViewToolbarSelector = {
  /** Title used by the host-owned selection modal. */
  title: LocalizedString;
  /** Opt in only if the toolbar targets the same sources as the focused view. */
  supportsNotificationFocus?: boolean;
  /** Compact control rendered in the main toolbar, in place of the composition selector. */
  renderTrigger: (ctx: {
    open: () => void;
    notificationCameraSources?: RenderViewContext["notificationCameraSources"];
  }) => import("react").ReactNode;
  /** Contents rendered inside the host-owned modal. */
  renderContent: (ctx: { close: () => void }) => import("react").ReactNode;
};

export type RenderViewDefinition = {
  /** Set false when the view can operate on an empty composition. */
  requiresCompositionElements?: boolean;
  group?: "space" | "cameras" | "panorama";
  /** Preconditions only: an available view still validates its sources when opened. */
  availability?: (context: { elements: CompositionElement[] }) => {
    available: boolean; reason: LocalizedString; elementId?: string; initialAction?: string;
  };
  id: string;
  name: LocalizedString;
  description?: LocalizedString;
  icon?: string;
  order?: number;
  toolbarSelector?: RenderViewToolbarSelector;
  render: (ctx: RenderViewContext) => import("react").ReactNode;
  renderSettings?: (ctx: {
    i18n: HostI18n;
    settings: Record<string, unknown>;
    updateSettings: (patch: Record<string, unknown>) => void;
  }) => import("react").ReactNode;
};

export type EditorToolGroup = {
  id: string;
  name?: LocalizedString;
  order?: number;
};

export type EditorToolResource = {
  id: string;
  label: string;
  hint: string;
};

export type EditorToolPreparation = {
  resources: EditorToolResource[];
  message: string;
  settings?: { panelId: string; label: string; params?: Record<string, string> };
};

export type EditorTool = {
  emptyCompositionAction?: "room";
  id: string;
  name: LocalizedString;
  description?: LocalizedString;
  icon?: string;
  group?: EditorToolGroup;
  order?: number;
  /** Adjacent tools sharing the same variant group are presented in one picker. */
  variants?: { id: string; name: LocalizedString };
  /** Keep this action accessible with the tool drawer closed. */
  quickAccess?: LocalizedString;
  /** Optional read-only selection before arming the tool. No element is created by this operation. */
  prepare?: (signal: AbortSignal) => Promise<EditorToolPreparation>;
  createSession: (ctx: EditorToolContext) => EditorToolSession;
};

/** Extension-owned selection; endpoint returns an authorized NotificationsPage.
 * Selection is opaque to the host. Missing providers must never fall back globally.
 */
export type NotificationHistoryFilter = {
  id: string;
  renderSummary?: (context: { value: string }) => import("react").ReactNode;
  render: (context: { value: string | null; onChange: (value: string | null) => void }) => import("react").ReactNode;
  endpoint: (value: string) => string;
  subscribe?: (invalidate: () => void) => () => void;
};

/** Optional extension-owned history consultation. Opening a source loads its authorized details. */
export type NotificationHistoryAssistant = {
  id: string;
  name: LocalizedString;
  render: (context: {
    query: string;
    dataFilter?: Record<string, string>;
    selection?: { id: string; value: string };
    priorities: string[];
    types: string[];
    visual: boolean;
    createdAfter?: number;
    createdBefore?: number;
    onOpenNotification: (id: string) => Promise<void>;
  }) => import("react").ReactNode;
};

/** A contextual contribution to an existing composition element editor. */
export type ElementEditorPanel = {
  id: string;
  elementType: string;
  render: (context: { compositionId: string; element: CompositionElement; elements: CompositionElement[] }) => import("react").ReactNode;
};

export type ToposyncHost = {
  registerElementType: (elementType: ElementType) => void;
  registerElementEditorPanel?: (panel: ElementEditorPanel) => void;
  registerNotificationRenderer: (renderer: NotificationRenderer) => void;
  registerNotificationHistoryFilter?: (filter: NotificationHistoryFilter) => void;
  registerNotificationHistoryAssistant?: (assistant: NotificationHistoryAssistant) => void;
  registerNotificationDetailPanel?: (panel: NotificationDetailPanel) => void;
  registerEditorTool: (tool: EditorTool) => void;
  registerFileDropHandler: (handler: FileDropHandler) => void;
  registerSettingsPanel: (panel: SettingsPanel) => void;
  registerPipelineReviewPanel?: (panel: PipelineReviewPanel) => void;
  registerPipelineOperatorPanel: (panel: PipelineOperatorPanel) => void;
  registerRenderView: (view: RenderViewDefinition) => void;
  registerTheme: (theme: ThemeDefinition) => void;
  api: HostApi;
  i18n: HostI18n;
  ui: HostUi;
};

export * from "./basePath";
/** Share keyboard ownership between host and extension body-portal dialogs.
 * Call on open and invoke the returned cleanup on close/unmount.
 * Additive local API: older hosts may not export these functions at runtime.
 */
export declare function activateModalFocus(panel: HTMLElement, onClose: () => void): () => void;
export declare function isActiveModalFocus(panel: HTMLElement | null): boolean;
