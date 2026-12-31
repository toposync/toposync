import { mergeElement, resolveInitialViewArea } from "./compositionGeometry";
import { CompositionHistory } from "./compositionHistory";
import { Icon } from "./Icon";
import { CompositionSession, FirstSpaceConflict } from "./compositionSession";
import { CompositionSaveNotice } from "./CompositionSaveNotice";
import { FileDropNotice } from "./editor/FileDropNotice";
import { ConfigurationNotice } from "./ConfigurationNotice";
import type { GeographicView } from "./geographic/GeographicMap";
import { StreamingAvailabilityBoundary, StreamingAvailabilityContext } from "./streams/StreamingAvailability";
import { connectDesktop } from "../util/desktopNotifications";
import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";

import type {
  CompositionElement,
  CompositionElementPatch,
  ElementType,
  Notification,
  ThemeDefinition,
  GraphicsQuality,
  ViewSettings,
  WallHeightPreset,
} from "@toposync/plugin-api";
import { AccountNotice } from "./firstSteps";
import { fetchToposync, resolveToposyncUrl } from "@toposync/plugin-api";

import {
  deleteAccessUser,
  listAccessUsers,
  getComposition,
  getDevice,
  getNotification,
  getNotificationsCount,
  getSettings,
  isAbortError,
  listCompositions,
  listNotifications,
  markNotificationsViewed,
  emitEvent,
  patchExtensionSettings,
  setInstallationTimezone,
  patchAccessUser,
  createAccessUser,
  startAccessUserPairing,
} from "../util/api";
import type { AppSettings, AuthUser, Composition, NotificationsCount } from "../util/api";
import { compositionDisplayName } from "../util/compositionName";
import { i18n, resolveLocalizedString } from "../util/i18n";
import { resolveNotificationPeriod } from "../util/notificationPeriod";
import { createExtensionRegistry, type ExtensionServices } from "../util/extensionRegistry";
import { useExtensionActivation } from "./useExtensionActivation";
import { ExtensionActivationNotice } from "./ExtensionActivationNotice";
import { markToposyncPerformance } from "../util/performance";
import {
  applyTheme,
  applyUserVisualPreferences,
  DEFAULT_THEME_ID,
  isBuiltinThemeId,
  loadThemeId,
  loadViewport3DBackground,
  saveThemeId,
  saveViewport3DBackground,
  THEME_DEFAULT_ACCENT_INTENSITY,
  THEME_DEFAULT_TRANSPARENCY,
  type BuiltinThemeId,
  type Viewport3DBackground,
} from "../util/theme";
import { collectionPath, getPreviousPathname, navigate, replace, usePathname, useSearch } from "./router";
import { Viewport2D } from "./Viewport2D";
import { ActivityMapElementTypes } from "./notifications/ActivityEvidenceMap";
import { NavigableViewport } from "./NavigableViewport";
import { ImageMaskEditor } from "./screens/pipelines/editor/panels/ImageDrawModals";
import { CropRectangleDrawModal } from "./screens/pipelines/editor/panels/ImageDrawModals";
import { createMeasurementLineElementType } from "./editor/measurementLineElementType";
import { builtinNotificationRenderers, notificationPriority } from "./notifications/pipelinesNotifications";
import { attachEphemeralImage, createEphemeralImageSession, withoutEphemeralImage, type EphemeralImageLease } from "./notifications/ephemeralImage";
import { CompositionEditorScreen } from "./screens/CompositionEditorScreen";
import {
  MainScreen,
  NOTIFICATIONS_FILTER_STORAGE_KEY,
  loadNotificationsFilter,
  type NotificationsFilter,
} from "./screens/MainScreen";
import { PipelinesScreen } from "./screens/PipelinesScreen";
import { ProcessingServersScreen } from "./screens/ProcessingServersScreen";
import { SettingsScreen } from "./screens/SettingsScreen";
import { AccessScreen } from "./screens/AccessScreen";
import { StreamsDashboard, type StreamsDashboardContext } from "./streams/StreamsDashboard";
import { StreamTransportDebugScreen } from "./streams/StreamTransportDebugScreen";

type Screen = "main" | "editor";
const AUTOMATIC_NOTICES_PREFIX = "/notifications/automatic/";
const PIPELINE_NOTICES_PREFIX = "/notifications/pipelines/";

function pipelineHistoryScope(pathname: string): string | null {
  if (!pathname.startsWith(PIPELINE_NOTICES_PREFIX)) return null;
  const name = pathname.slice(PIPELINE_NOTICES_PREFIX.length);
  try {
    const decoded = decodeURIComponent(name);
    return decoded.length <= 120 && /^[a-zA-Z_][a-zA-Z0-9_]*$/.test(decoded) ? decoded : "";
  } catch { return ""; }
}

const NOTIFICATIONS_QUERY_DEBOUNCE_MS = 250;
const VIEW_SETTINGS_STORAGE_KEY = "toposync.view.v1";
const RENDER_MODE_STORAGE_KEY = "toposync.render_mode.v1";
const SPATIAL_VIDEO_EXTENSION_ID = "com.toposync.spatial_video";
type RenderViewSettingsMap = Record<string, Record<string, unknown>>;

function isWallHeightPreset(value: unknown): value is WallHeightPreset {
  return value === "low" || value === "medium" || value === "high";
}

function isGraphicsQuality(value: unknown): value is GraphicsQuality {
  return value === "simplified" || value === "detailed";
}

function wallHeightForPreset(preset: WallHeightPreset): number {
  if (preset === "low") return 0.6;
  if (preset === "medium") return 1.4;
  return 2.7;
}

function loadViewSettingsRecord(): Record<string, unknown> {
  try {
    const raw = localStorage.getItem(VIEW_SETTINGS_STORAGE_KEY);
    if (!raw) return {};
    return asRecord(JSON.parse(raw));
  } catch {
    return {};
  }
}

function loadWallHeightPreset(): WallHeightPreset {
  const rec = loadViewSettingsRecord();
  const preset = rec.wall_height_preset;
  return isWallHeightPreset(preset) ? preset : "high";
}

function loadGhostWalls(): boolean {
  const rec = loadViewSettingsRecord();
  return rec.ghost_walls === true;
}

function loadGraphicsQuality(): GraphicsQuality {
  const rec = loadViewSettingsRecord();
  const raw = rec.graphics_quality;
  return isGraphicsQuality(raw) ? raw : "simplified";
}

function loadRenderViewSettings(): RenderViewSettingsMap {
  const rec = loadViewSettingsRecord();
  const raw = rec.render_view_settings;
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
  const out: RenderViewSettingsMap = {};
  for (const [id, value] of Object.entries(raw as Record<string, unknown>)) {
    if (value && typeof value === "object" && !Array.isArray(value)) out[id] = value as Record<string, unknown>;
  }
  return out;
}

function saveViewSettings(
  preset: WallHeightPreset,
  ghostWalls: boolean,
  graphicsQuality: GraphicsQuality,
  renderViewSettings: RenderViewSettingsMap,
): void {
  try {
    localStorage.setItem(
      VIEW_SETTINGS_STORAGE_KEY,
      JSON.stringify({
        wall_height_preset: preset,
        ghost_walls: ghostWalls,
        graphics_quality: graphicsQuality,
        render_view_settings: renderViewSettings,
      }),
    );
  } catch {
    // ignore
  }
}

function asString(v: unknown, fallback: string): string {
  return typeof v === "string" ? v : fallback;
}

function asRecord(v: unknown): Record<string, unknown> {
  if (v && typeof v === "object" && !Array.isArray(v)) return v as Record<string, unknown>;
  return {};
}

function parseIsoMillis(iso: string | undefined): number {
  if (!iso) return 0;
  const ts = Date.parse(iso);
  return Number.isFinite(ts) ? ts : 0;
}

function notificationCreatedMillis(notification: Notification): number {
  return parseIsoMillis(notification.createdAt);
}

function compareNotificationsByCreatedDesc(left: Notification, right: Notification): number {
  const rightTs = notificationCreatedMillis(right);
  const leftTs = notificationCreatedMillis(left);
  if (leftTs !== rightTs) {
    return rightTs - leftTs;
  }
  const rightUpdated = parseIsoMillis(right.updatedAt);
  const leftUpdated = parseIsoMillis(left.updatedAt);
  if (leftUpdated !== rightUpdated) {
    return rightUpdated - leftUpdated;
  }
  return asString(right.id, "").localeCompare(asString(left.id, ""));
}

function sortNotificationIdsByCreatedDesc(
  ids: Iterable<string>,
  byId: Record<string, Notification>,
): string[] {
  return Array.from(new Set(ids))
    .filter((id) => Boolean(byId[id]))
    .sort((leftId, rightId) => compareNotificationsByCreatedDesc(byId[leftId], byId[rightId]));
}

function notificationMatchesDataFilter(notification: Notification, filter: NotificationsFilter): boolean {
  if (filter.timeRange) {
    const created = Date.parse(notification.createdAt ?? "") / 1000;
    if (!Number.isFinite(created) || created < filter.timeRange.createdAfter || created >= filter.timeRange.createdBefore) return false;
  }
  const data = asRecord(asRecord(notification.payload).data);
  return Object.entries(filter.dataFilter ?? {}).every(([path, expected]) => {
    if (path === "@pipeline_name") {
      const payload = asRecord(notification.payload);
      return payload.source === "pipelines" && payload.pipeline_name === expected;
    }
    let value: unknown = data;
    for (const key of path.split(".")) {
      const record = asRecord(value);
      value = Object.prototype.hasOwnProperty.call(record, key) ? record[key] : undefined;
    }
    return typeof value === "string" && value === expected;
  });
}

function notificationMatchesFilter(notification: Notification, filter: NotificationsFilter): boolean {
  if (!filter.priorities.includes(notificationPriority(notification))) return false;
  if (!notificationMatchesDataFilter(notification, filter)) return false;
  if (filter.types.length > 0 && !filter.types.includes(notification.type)) return false;
  const normalize = (value: string) => value.toLowerCase().normalize("NFD").replace(/\p{Mn}/gu, "");
  const terms = normalize(filter.query).trim().split(/\s+/).filter(Boolean);
  const data = asRecord(asRecord(notification.payload).data);
  const source = asRecord(data.source);
  const translations = asRecord(asRecord(notification.payload).localized_text);
  const translated = ["en", "pt-BR"].flatMap(locale => {
    const copy = asRecord(translations[locale]);
    return [copy.title, copy.description];
  });
  const text = normalize([notification.title, notification.description, ...translated, data.camera_name, data.area_label,
    source.source_name]
    .filter((value): value is string => typeof value === "string").join(" "));
  return terms.every((term) => text.includes(term));
}

function stringArraysEqual(left: readonly string[], right: readonly string[]): boolean {
  if (left.length !== right.length) return false;
  return left.every((value, index) => value === right[index]);
}

function notificationFilterFacetsEqual(left: NotificationsFilter, right: NotificationsFilter): boolean {
  return left.automaticRuleId === right.automaticRuleId && left.timeRange?.createdAfter === right.timeRange?.createdAfter && left.timeRange?.createdBefore === right.timeRange?.createdBefore
    && left.timeRange?.timezone === right.timeRange?.timezone && left.period?.preset === right.period?.preset
    && left.period?.start === right.period?.start && left.period?.end === right.period?.end
    && left.extension?.id === right.extension?.id && left.extension?.value === right.extension?.value
    && stringArraysEqual(left.priorities, right.priorities) && stringArraysEqual(left.types, right.types)
    && Object.keys(left.dataFilter ?? {}).length === Object.keys(right.dataFilter ?? {}).length
    && Object.entries(left.dataFilter ?? {}).every(([key, value]) => right.dataFilter?.[key] === value);
}

function notificationFiltersEqual(left: NotificationsFilter, right: NotificationsFilter): boolean {
  return notificationFilterFacetsEqual(left, right) && left.query === right.query && (left.semantic || false) === (right.semantic || false);
}

function isOpenRealtimeNotification(notification: Notification | null | undefined): boolean {
  if (!notification) return false;
  const payload = asRecord(notification.payload);
  return asString(payload.status, "").trim().toLowerCase() === "open" && payload.realtime === true;
}

function defaultComposition(): Composition {
  return { id: "ground", name: "Térreo", meta: { default_name_key: "ground" }, elements: [] };
}

function extensionIdFromElementType(type: string): string | null {
  const parts = type.split(".").filter(Boolean);
  if (parts.length < 3) return null;
  if (parts[0] !== "com" || parts[1] !== "toposync") return null;
  return parts.slice(0, 3).join(".");
}

function loadSavedRenderMode(): string {
  try {
    return localStorage.getItem(RENDER_MODE_STORAGE_KEY)?.trim() || "3d";
  } catch {
    return "3d";
  }
}

function newId(): string {
  const cryptoAny = crypto as unknown as { randomUUID?: () => string };
  return cryptoAny.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

type AppProps = {
  suspendedActivities?: boolean;
  authUser: AuthUser | null;
  authMode: string;
  editorAccess?: import("../util/api").AuthStatus["editor_access"];
  onLogout: () => Promise<void>;
};

type NotificationsState = {
  byId: Record<string, Notification>;
  visibleIds: string[];
  resolvedOnServer?: boolean;
};

function notificationHistoryRefreshMode(filter: NotificationsFilter, resolvedOnServer: boolean): "manual" | "automatic" | "none" {
  if (filter.semantic && filter.query.trim()) return "manual";
  return filter.automaticRuleId || filter.extension || resolvedOnServer ? "automatic" : "none";
}

function mergeNotificationPage(
  prev: NotificationsState,
  pageNotifications: readonly Notification[],
  options: { replaceVisible: boolean; filter: NotificationsFilter; resolvedOnServer?: boolean; ranked?: boolean },
): NotificationsState {
  const byId = { ...prev.byId };
  for (const raw of pageNotifications) {
    const notification = withoutEphemeralImage(raw);
    const existing = byId[notification.id];
    byId[notification.id] = existing ? { ...withoutEphemeralImage(existing), ...notification } : notification;
  }

  const pageIds = pageNotifications.map((notification) => notification.id);
  const ranked = options.ranked ?? Boolean(options.filter.semantic && options.filter.query.trim());
  if (options.resolvedOnServer || options.filter.extension || options.filter.automaticRuleId) return {
    byId, resolvedOnServer: true,
    visibleIds: ranked ? pageIds : sortNotificationIdsByCreatedDesc(
      options.replaceVisible ? pageIds : [...prev.visibleIds, ...pageIds], byId),
  };
  if (ranked) return { byId, visibleIds: pageIds };
  const pageIdSet = new Set(pageIds);
  const retainedVisibleIds = options.replaceVisible
    ? prev.visibleIds.filter((id) => {
        if (pageIdSet.has(id)) return false;
        const notification = byId[id];
        return notification ? notificationMatchesFilter(notification, options.filter) : false;
      })
    : prev.visibleIds;
  const nextIds = [...retainedVisibleIds, ...pageIds];

  return {
    byId,
    visibleIds: sortNotificationIdsByCreatedDesc(nextIds, byId),
  };
}

function upsertNotificationInState(
  prev: NotificationsState,
  next: Notification,
  filter: NotificationsFilter,
): NotificationsState {
  next = withoutEphemeralImage(next);
  if (filter.extension || filter.automaticRuleId) {
    const previous = prev.byId[next.id];
    if (previous && Object.keys({ ...previous, ...next }).every(key => JSON.stringify((previous as unknown as Record<string, unknown>)[key]) === JSON.stringify((next as unknown as Record<string, unknown>)[key]))) return prev;
    const byId = { ...prev.byId };
    delete byId[next.id];
    return { ...prev, byId, visibleIds: prev.visibleIds.filter(id => id !== next.id) };
  }
  const existing = prev.byId[next.id];
  const merged = existing ? { ...withoutEphemeralImage(existing), ...next } : next;
  const byId = { ...prev.byId, [next.id]: merged };
  if (!notificationMatchesDataFilter(merged, filter)) return { ...prev, byId, visibleIds: prev.visibleIds.filter(id => id !== next.id) };
  // A relevância depende do modelo; eventos novos não entram por coincidência literal.
  if (prev.resolvedOnServer || (filter.semantic && filter.query.trim())) return { ...prev, byId };
  const visible = new Set(prev.visibleIds);
  if (notificationMatchesFilter(merged, filter)) {
    visible.add(next.id);
  } else {
    visible.delete(next.id);
  }
  return {
    byId,
    visibleIds: sortNotificationIdsByCreatedDesc(visible, byId),
  };
}

export function App({ authUser, authMode, editorAccess, suspendedActivities, onLogout }: AppProps): React.ReactElement {
  useLayoutEffect(() => { if (authUser) connectDesktop(); }, [authUser]);
  const { locale } = i18n.useI18n();
  const pathname = usePathname();
  const search = useSearch();
  const [firstSpacePending, setFirstSpacePending] = useState(false);
  const [canManageSpaces, setCanManageSpaces] = useState<boolean>();
  const [editorInitialToolResourceId, setEditorInitialToolResourceId] = useState<string>();
  const toolSettingsOpen = useRef(false);
  const firstSpaceCreated = useRef(false);
  const [screen, setScreen] = useState<Screen>("main");
  const geographicView = useRef<GeographicView | null>(null);
  const editorReturnPath = useRef<string | null>(null);
  const [editorReturnElementId, setEditorReturnElementId] = useState<string | null>(null);
  const [editorInitialToolId, setEditorInitialToolId] = useState<string>();
  const [editorInitialAction, setEditorInitialAction] = useState<string | undefined>(undefined);
  const [registry] = useState(() => createExtensionRegistry(createMeasurementLineElementType()));
  const {
    elementTypesById, historyAssistants, notificationHistoryFilters, notificationDetailPanelsById,
    notificationRenderersById, elementEditorPanels, editorToolsById, fileDropHandlersById, settingsPanelsById,
    pipelineReviewPanels, pipelineOperatorPanelsByOperatorId, renderViewsById, themesById,
  } = useSyncExternalStore(registry.subscribe, registry.getSnapshot, registry.getSnapshot);
  const fileDropHandlers = useMemo(() => Object.values(fileDropHandlersById), [fileDropHandlersById]);
  const [historyRequest, setHistoryRequest] = useState<{ selection: { id: string; value: string }; returnToNotification?: string } | null>(null);
  const [notificationsError, setNotificationsError] = useState(false);
  const [notificationsState, setNotificationsState] = useState<NotificationsState>({
    byId: {},
    visibleIds: [],
  });
  const [savedNotificationsFilter, setNotificationsFilter] = useState<NotificationsFilter>(() => loadNotificationsFilter());
  const automaticRuleId = pathname.startsWith(AUTOMATIC_NOTICES_PREFIX) ? pathname.slice(AUTOMATIC_NOTICES_PREFIX.length) : null;
  const pipelineName = pipelineHistoryScope(pathname);
  const scopedHistory = pipelineName !== null || automaticRuleId !== null;
  const notificationsFilter = useMemo<NotificationsFilter>(() => pipelineName !== null ? {
    priorities: ["high", "medium", "low"], types: [], query: "", dataFilter: { "@pipeline_name": pipelineName || "!invalid!" },
  } : automaticRuleId === null ? savedNotificationsFilter : {
    priorities: ["high", "medium", "low"], types: [], query: "", automaticRuleId: automaticRuleId || "unavailable",
  }, [pipelineName, automaticRuleId, savedNotificationsFilter]);
  const [notificationsRequestFilter, setNotificationsRequestFilter] = useState<NotificationsFilter>(notificationsFilter);
  const [notificationsSearchStatus, setNotificationsSearchStatus] = useState<import("../util/api").NotificationSearchStatus>();
  const [notificationsCursor, setNotificationsCursor] = useState<number | null>(null);
  const [notificationsHasMore, setNotificationsHasMore] = useState(true);
  const [notificationsLoading, setNotificationsLoading] = useState(false);
  const [notificationsSyncRevision, setNotificationsSyncRevision] = useState(0);
  const [notificationsHistoryChanged, setNotificationsHistoryChanged] = useState(false);
  const notificationsResolvedOnServerRef = useRef(false);
  const notificationsLoadedFilterRef = useRef<NotificationsFilter | null>(null);
  useLayoutEffect(() => { notificationsResolvedOnServerRef.current = Boolean(notificationsState.resolvedOnServer); }, [notificationsState.resolvedOnServer]);
  const [notificationsCount, setNotificationsCount] = useState<NotificationsCount>({
    total: 0,
    by_priority: { low: 0, medium: 0, high: 0 },
    unread_total: 0,
    unread_by_priority: { low: 0, medium: 0, high: 0 },
  });
  const [activeNotificationId, setActiveNotificationId] = useState<string | null>(null);
  const [historySource, setHistorySource] = useState<{ id: string; notification: Notification | null } | null>(null);
  const historySourceRef = useRef(historySource);
  const historySourceRead = useRef<AbortController | null>(null);
  useLayoutEffect(() => { historySourceRef.current = historySource; }, [historySource]);
  useEffect(() => () => historySourceRead.current?.abort(), []);
  // Pixels exist only in this selected-detail lease, never notificationsState.
  const [activeImageLease, setActiveImageLease] = useState<EphemeralImageLease | null>(null);
  const activeImageSessionRef = useRef<ReturnType<typeof createEphemeralImageSession> | null>(null);
  const lastUserInteractionTsRef = useRef<number>(Date.now());
  const hasManualNotificationSelectionRef = useRef(false);
  const notificationDetailsOpenRef = useRef(false);
  const setNotificationDetailsOpen = useCallback((open: boolean) => {
    notificationDetailsOpenRef.current = open;
  }, []);
  const markNotificationsViewedInFlightRef = useRef<Promise<void> | null>(null);
  const notificationsFilterRef = useRef<NotificationsFilter>(notificationsRequestFilter);
  const notificationsListRequestRef = useRef(0);
  const notificationsListAbortRef = useRef<AbortController | null>(null);
  const notificationsMoreAbortRef = useRef<AbortController | null>(null);
  const notificationsCountAbortRef = useRef<AbortController | null>(null);
  const activeNotificationFetchAbortRef = useRef<AbortController | null>(null);
  const activeNotificationRefreshAbortRef = useRef<AbortController | null>(null);
  const mainViewportReadyMarkedRef = useRef(false);
  const [session] = useState(() => new CompositionSession(defaultComposition()));
  const { composition, compositions, generation, transitionPending, saveState } = useSyncExternalStore(
    session.subscribe, session.getSnapshot, session.getSnapshot,
  );
  useEffect(session.connect, [session]);
  const activeCompositionId = composition.id;
  // A new item can become active automatically. Only a user selection should override the saved area.
  const [requestedFrame, setRequestedFrame] = useState<{ compositionId: string; notificationId: string } | null>(null);
  const hasRequestedFrame = requestedFrame?.compositionId === activeCompositionId && requestedFrame.notificationId === activeNotificationId;
  useEffect(() => {
    if (requestedFrame && !hasRequestedFrame) setRequestedFrame(null);
  }, [requestedFrame, hasRequestedFrame]);
  const initialViewArea = useMemo(
    () => resolveInitialViewArea(composition.meta?.initial_view_area_id, composition.elements, elementTypesById),
    [composition.meta?.initial_view_area_id, composition.elements, elementTypesById],
  );
  // Derive labels only for the views. Changing language must never schedule a composition save.
  const compositionLabel = compositionDisplayName(composition, locale);
  const compositionLabels = useMemo(() => compositions.map(item => ({
    ...item, name: compositionDisplayName(item, locale),
  })), [compositions, locale]);
  const [compositionLoaded, setCompositionLoaded] = useState(false);
  const [mainViewportReady, setMainViewportReady] = useState(false);
  const [backendAvailable, setBackendAvailable] = useState(false);
  const [wallHeightPreset, setWallHeightPreset] = useState<WallHeightPreset>(() => loadWallHeightPreset());
  const [ghostWalls, setGhostWalls] = useState<boolean>(() => loadGhostWalls());
  const [graphicsQuality, setGraphicsQuality] = useState<GraphicsQuality>(() => loadGraphicsQuality());
  const [renderViewSettings, setRenderViewSettings] = useState<RenderViewSettingsMap>(() => loadRenderViewSettings());
  const [themeId, setThemeId] = useState<string>(() => loadThemeId());
  const [viewport3dBackground, setViewport3dBackground] = useState<Viewport3DBackground>(() => loadViewport3DBackground());
  const [settings, setSettings] = useState<AppSettings>({ core: {}, extensions: {} });

  const drawingHistory = useMemo(() => new CompositionHistory(), [screen, generation]);

  useLayoutEffect(() => {
    try {
      localStorage.setItem(NOTIFICATIONS_FILTER_STORAGE_KEY, JSON.stringify(savedNotificationsFilter));
    } catch {
      // ignore
    }
  }, [savedNotificationsFilter]);

  useLayoutEffect(() => {
    notificationsFilterRef.current = notificationsRequestFilter;
  }, [notificationsRequestFilter]);

  const notifications = useMemo(
    () => notificationsState.visibleIds.map((id) => notificationsState.byId[id]).filter((item): item is Notification => Boolean(item)),
    [notificationsState],
  );

  const selectedNotification = activeNotificationId && historySource?.id === activeNotificationId ? historySource.notification : activeNotificationId ? notificationsState.byId[activeNotificationId] ?? null : null;
  const activeNotification = useMemo(() => attachEphemeralImage(
    selectedNotification, backendAvailable ? activeImageLease : null,
  ), [selectedNotification, backendAvailable, activeImageLease]);

  useLayoutEffect(() => { setActiveImageLease(null); }, [activeNotificationId, backendAvailable]);

  const abortNotificationListRequests = useCallback(() => {
    notificationsListAbortRef.current?.abort();
    notificationsListAbortRef.current = null;
    notificationsMoreAbortRef.current?.abort();
    notificationsMoreAbortRef.current = null;
  }, []);

  useEffect(() => {
    return () => {
      abortNotificationListRequests();
      notificationsCountAbortRef.current?.abort();
      notificationsCountAbortRef.current = null;
      activeNotificationFetchAbortRef.current?.abort();
      activeNotificationFetchAbortRef.current = null;
      activeNotificationRefreshAbortRef.current?.abort();
      activeNotificationRefreshAbortRef.current = null;
    };
  }, [abortNotificationListRequests]);

  useEffect(() => {
    const currentRequestFilter = notificationsFilterRef.current;
    if (notificationFiltersEqual(currentRequestFilter, notificationsFilter)) return;

    abortNotificationListRequests();
    if (backendAvailable && mainViewportReady) setNotificationsLoading(true);

    if (!notificationFilterFacetsEqual(currentRequestFilter, notificationsFilter)) {
      setNotificationsRequestFilter(notificationsFilter);
      return;
    }

    const handle = window.setTimeout(() => {
      setNotificationsRequestFilter(notificationsFilter);
    }, NOTIFICATIONS_QUERY_DEBOUNCE_MS);

    return () => window.clearTimeout(handle);
  }, [abortNotificationListRequests, backendAvailable, mainViewportReady, notificationsFilter]);

  const notificationRenderers = useMemo(
    () => [...Object.values(notificationRenderersById), ...builtinNotificationRenderers],
    [notificationRenderersById],
  );

  const viewSettings: ViewSettings = useMemo(
    () => ({
      wallHeightPreset,
      wallHeight: wallHeightForPreset(wallHeightPreset),
      ghostWalls,
      graphicsQuality,
      renderViewSettings,
    }),
    [ghostWalls, graphicsQuality, renderViewSettings, wallHeightPreset],
  );

  useEffect(() => {
    saveViewSettings(wallHeightPreset, ghostWalls, graphicsQuality, renderViewSettings);
  }, [ghostWalls, graphicsQuality, renderViewSettings, wallHeightPreset]);

  const patchRenderViewSettings = useCallback((viewId: string, patch: Record<string, unknown>) => {
    setRenderViewSettings((prev) => ({
      ...prev,
      [viewId]: {
        ...(prev[viewId] ?? {}),
        ...(patch ?? {}),
      },
    }));
  }, []);

  useEffect(() => {
    saveThemeId(themeId);
  }, [themeId]);

  useEffect(() => {
    saveViewport3DBackground(viewport3dBackground);
  }, [viewport3dBackground]);

  useEffect(() => {
    applyUserVisualPreferences({
      transparency: THEME_DEFAULT_TRANSPARENCY,
      accentIntensity: THEME_DEFAULT_ACCENT_INTENSITY,
      viewport3dBackground,
    });
  }, [viewport3dBackground]);

  const resolvedTheme = useMemo((): { baseThemeId: BuiltinThemeId; overridesTheme: ThemeDefinition | null } => {
    if (isBuiltinThemeId(themeId)) {
      return { baseThemeId: themeId, overridesTheme: null };
    }
    const overridesTheme = themesById[themeId] ?? null;
    if (overridesTheme && isBuiltinThemeId(overridesTheme.id)) {
      return { baseThemeId: overridesTheme.id, overridesTheme };
    }
    return { baseThemeId: DEFAULT_THEME_ID, overridesTheme };
  }, [themeId, themesById]);

  useEffect(() => {
    applyTheme(resolvedTheme.baseThemeId, resolvedTheme.overridesTheme);
  }, [resolvedTheme.baseThemeId, resolvedTheme.overridesTheme]);

  const themeOptions = useMemo<ThemeDefinition[]>(() => {
    const builtinThemes: ThemeDefinition[] = [
      {
        id: "topo-day",
        name: { key: "core.ui.settings.theme.topo_day", fallback: "Topo Day" },
        description: { key: "core.ui.settings.theme.topo_day_desc", fallback: "Paper background with crisp frost surfaces." },
      },
      {
        id: "topo-night",
        name: { key: "core.ui.settings.theme.topo_night", fallback: "Topo Night" },
        description: { key: "core.ui.settings.theme.topo_night_desc", fallback: "Deep contrast with controlled glass depth." },
      },
    ];
    const customThemes = Object.values(themesById).filter((theme) => !isBuiltinThemeId(theme.id) && theme.id !== "default");
    return [
      ...builtinThemes,
      ...customThemes,
    ];
  }, [themesById]);

  const elementTypesRef = useRef<Record<string, ElementType>>(elementTypesById);
  useLayoutEffect(() => {
    elementTypesRef.current = elementTypesById;
  }, [elementTypesById]);

  const elementTypesStore = useMemo(() => {
    const listeners = new Set<() => void>();
    return {
      getSnapshot: () => elementTypesRef.current,
      subscribe: (listener: () => void) => {
        listeners.add(listener);
        return () => listeners.delete(listener);
      },
      notify: () => {
        for (const listener of listeners) listener();
      },
    };
  }, []);

  useEffect(() => {
    elementTypesStore.notify();
  }, [elementTypesById, elementTypesStore]);

  const canConfigure = authMode === "bypass" || authUser?.role === "owner" || authUser?.role === "admin";
  const canEditComposition = editorAccess?.composition ?? canConfigure;
  const compositionWriteAccess = useRef(canEditComposition);
  compositionWriteAccess.current = canEditComposition;
  const host: ExtensionServices = useMemo(
    () => ({
      api: {
        emitEvent,
        getDevice,
        fetch: (input, init) => fetchToposync(input, init),
        resolveUrl: resolveToposyncUrl,
      },
      i18n,
      ui: {
        useActiveComposition: () => {
          const snapshot = useSyncExternalStore(session.subscribe, session.getSnapshot, session.getSnapshot);
          const { id, name, elements } = snapshot.composition;
          const canEdit = () => compositionWriteAccess.current && snapshot.generation > 0
            && session.canEdit(snapshot.generation) && session.current.id === id;
          return {
            id, name, elements, canEdit: canEdit(),
            pendingSave: ["dirty", "saving", "newer"].includes(snapshot.saveState),
            saveFailed: snapshot.saveState === "failed",
            retrySave: () => { if (canEdit()) session.retrySave(); },
            updateElementProps(elementId, patch) {
              const current = session.current;
              if (!canEdit() || !current.elements.some(element => element.id === elementId)) return;
              session.edit({
                ...current,
                elements: current.elements.map(element => element.id === elementId
                  ? { ...element, props: { ...element.props, ...patch } } : element),
              });
            },
          };
        },
        openNotificationHistory: (selection, returnToNotification) => {
          setHistoryRequest({ selection, returnToNotification });
          navigate("/");
        },
        NavigableViewport,
        ImageMaskEditor,
        CameraRegionEditor: ({ open, cameraId, sourceId, values, onChange, onClose, onSnapshotBindingChange, onConfirm }) => sourceId ? (
          <CropRectangleDrawModal open={open} onClose={onClose} units="percent" values={values} onChange={onChange}
            snapshotSource={{ kind: "camera", cameraId, sourceId }} onSnapshotBindingChange={onSnapshotBindingChange} onConfirm={onConfirm} />
        ) : null,
        Viewport2DReplica: ({
          session: toolSession,
          className,
          style,
          initialFit,
          initialCenter,
          initialScale,
          initialSpan,
          interactionMode,
          minScale,
          maxScale,
          displayRotationDegrees,
        }) => {
          const currentComposition = useSyncExternalStore(
            session.subscribe,
            session.getComposition,
            session.getComposition,
          );
          const currentElementTypes = useSyncExternalStore(
            elementTypesStore.subscribe,
            elementTypesStore.getSnapshot,
            elementTypesStore.getSnapshot,
          );

          return (
            <div className={className} style={{ position: "relative", ...style }}>
              <Viewport2D
                elements={currentComposition.elements}
                elementTypesById={currentElementTypes}
                interactionMode={interactionMode ?? "navigate"}
                activeToolSession={toolSession ?? null}
                enableKeyboardShortcuts={false}
                toolSnapToGrid={false}
                initialFit={initialFit}
                initialCenter={initialCenter}
                initialScale={initialScale}
                initialSpan={initialSpan}
                minScale={minScale}
                maxScale={maxScale}
                displayRotationDegrees={displayRotationDegrees}
              />
            </div>
          );
        },
        LiveViewPlayer: ({ cameraId, liveViewId, sourceId, active, controls, onFrame, context, className, style }) => {
          const normalizedContext: StreamsDashboardContext =
            context === "thumbnail" ||
            context === "large" ||
            context === "fullscreen" ||
            context === "pip" ||
            context === "ptz"
              ? context
              : "large";
          return (
            <div className={className} style={{ position: "relative", minHeight: 0, ...style }}>
              <StreamsDashboard
                uiVisible={true}
                isActive={active !== false}
                embedded={true}
                cameraId={cameraId}
                liveViewId={liveViewId}
                defaultContext={normalizedContext}
                sourceId={sourceId}
                controls={controls}
                onFrame={onFrame}
              />
            </div>
          );
        },
      },
    }),
    [],
  );

  const criticalExtensionIds = useMemo(() => {
    const ids = new Set<string>();
    for (const element of composition.elements) {
      const extensionId = extensionIdFromElementType(element.type);
      if (extensionId) ids.add(extensionId);
    }

    const savedRenderMode = loadSavedRenderMode();
    if (savedRenderMode === "spatial_video" || savedRenderMode === "spatial_video_3d") {
      ids.add(SPATIAL_VIDEO_EXTENSION_ID);
    }

    return Array.from(ids).sort((left, right) => left.localeCompare(right));
  }, [composition.elements]);

  const {
    criticalExtensionsLoaded, allExtensionsLoaded, streamingAvailability, extensionActivationDiagnostics, notice,
  } = useExtensionActivation(registry, host, compositionLoaded, criticalExtensionIds);

  useEffect(() => {
    let cancelled = false;

    async function hydrate() {
      try {
        const [index, fromBackend] = await Promise.all([listCompositions(), getComposition()]);
        if (cancelled) return;

        session.accept(fromBackend, index.compositions);
        setCanManageSpaces(index.can_manage);
        const needsSpace = Boolean(index.can_manage && index.first_space_pending);
        setFirstSpacePending(needsSpace);
        // Naming the first space does not depend on an extension settings request.
        if (needsSpace) setCompositionLoaded(true);
        setBackendAvailable(true);
        try {
          const loaded = await getSettings();
          if (!cancelled) setSettings(loaded);
        } catch (err) {
          console.error("Failed to load settings from backend", err);
        }
      } catch (err) {
        if (cancelled) return;
        console.error("Failed to load composition from backend", err);
        setBackendAvailable(false);
      } finally {
        if (!cancelled) {
          markToposyncPerformance("composition-loaded", {
            compositionId: session.current.id,
            elements: session.current.elements.length,
          });
          setCompositionLoaded(true);
        }
      }
    }

    void hydrate();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const bump = () => {
      lastUserInteractionTsRef.current = Date.now();
    };
    window.addEventListener("pointerdown", bump, { capture: true });
    window.addEventListener("keydown", bump, { capture: true });
    window.addEventListener("wheel", bump, { capture: true, passive: true });
    window.addEventListener("touchstart", bump, { capture: true, passive: true });
    return () => {
      window.removeEventListener("pointerdown", bump, true);
      window.removeEventListener("keydown", bump, true);
      window.removeEventListener("wheel", bump, true);
      window.removeEventListener("touchstart", bump, true);
    };
  }, []);

  const upsertNotification = useCallback((next: Notification, _op: "insert" | "update") => {
    activeImageSessionRef.current?.observe(next);
    const persistable = withoutEphemeralImage(next);
    setHistorySource(previous => previous?.id === next.id && previous.notification ? { id: next.id, notification: persistable } : previous);
    setNotificationsState((prev) => upsertNotificationInState(prev, persistable, notificationsFilterRef.current));
  }, []);

  const historyEndpoint = (filter: NotificationsFilter): string | undefined => {
    if (filter.automaticRuleId) return "/api/notifications?" + new URLSearchParams({ automatic_rule_id: filter.automaticRuleId });
    if (!filter.extension) return undefined;
    const provider = notificationHistoryFilters[filter.extension.id];
    if (!provider) throw new Error("Notification selection unavailable");
    const endpoint = provider.endpoint(filter.extension.value);
    if (!endpoint) throw new Error("Notification selection unavailable");
    return endpoint;
  };

  const refreshHistorySource = useCallback(async () => {
    const id = historySourceRef.current?.id;
    if (!id) return;
    historySourceRead.current?.abort();
    const controller = new AbortController(); historySourceRead.current = controller;
    setHistorySource(previous => previous?.id === id ? { id, notification: null } : previous);
    try {
      const notification = await getNotification(id, { signal: controller.signal });
      if (notification.id !== id) throw new Error("Unexpected notification response");
      if (!controller.signal.aborted) setHistorySource(previous => previous?.id === id ? { id, notification: withoutEphemeralImage(notification) } : previous);
    } catch {
      if (!controller.signal.aborted) {
        setHistorySource(previous => previous?.id === id ? null : previous);
        setActiveNotificationId(previous => previous === id ? null : previous);
        setNotificationsState(previous => {
          const { [id]: removed, ...byId } = previous.byId;
          return { byId, visibleIds: previous.visibleIds.filter(value => value !== id) };
        });
      }
    }
  }, []);

  useEffect(() => {
    const refresh = () => { void refreshHistorySource(); };
    const subscriptions = Object.values(notificationHistoryFilters).map(provider => provider.subscribe?.(refresh));
    window.addEventListener("focus", refresh);
    return () => { subscriptions.forEach(unsubscribe => unsubscribe?.()); window.removeEventListener("focus", refresh); };
  }, [notificationHistoryFilters, refreshHistorySource]);

  useEffect(() => {
    const provider = notificationsRequestFilter.extension && notificationHistoryFilters[notificationsRequestFilter.extension.id];
    if (!provider) return;
    const invalidate = () => {
      abortNotificationListRequests();
      setNotificationsState({ byId: {}, visibleIds: [] });
      setNotificationsRequestFilter(previous => ({ ...previous }));
    };
    const unsubscribe = provider.subscribe?.(invalidate);
    window.addEventListener("focus", invalidate);
    return () => { unsubscribe?.(); window.removeEventListener("focus", invalidate); };
  }, [notificationHistoryFilters, notificationsRequestFilter.extension, abortNotificationListRequests]);

  const activeNotificationIsOpenRealtime = useMemo(() => {
    return isOpenRealtimeNotification(activeNotification);
  }, [activeNotification]);

  useEffect(() => {
    if (!backendAvailable || firstSpacePending) return;
    notificationsCountAbortRef.current?.abort();
    const controller = new AbortController();
    notificationsCountAbortRef.current = controller;
    void (async () => {
      try {
        const count = await getNotificationsCount({ signal: controller.signal });
        if (controller.signal.aborted) return;
        setNotificationsCount(count);
      } catch (err) {
        if (isAbortError(err)) return;
        console.error("Failed to load notifications count", err);
      } finally {
        if (notificationsCountAbortRef.current === controller) notificationsCountAbortRef.current = null;
      }
    })();
    return () => {
      controller.abort();
    };
  }, [backendAvailable, firstSpacePending, notificationsSyncRevision]);

  useEffect(() => {
    if (!backendAvailable) return;
    if (!mainViewportReady || (notificationsRequestFilter.extension && !notificationHistoryFilters[notificationsRequestFilter.extension.id] && !allExtensionsLoaded)) {
      setNotificationsLoading(true);
      return;
    }

    abortNotificationListRequests();
    const controller = new AbortController();
    notificationsListAbortRef.current = controller;
    const requestId = notificationsListRequestRef.current + 1;
    notificationsListRequestRef.current = requestId;
    setNotificationsLoading(true);
    setNotificationsCursor(null);
    setNotificationsHistoryChanged(false);
    setNotificationsSearchStatus(undefined);
    setNotificationsError(false);
    setNotificationsHasMore(true);
    if (!notificationsLoadedFilterRef.current || !notificationFiltersEqual(notificationsLoadedFilterRef.current, notificationsRequestFilter)) {
      setNotificationsState((prev) => notificationsRequestFilter.extension ? { byId: {}, visibleIds: [] } : ({ ...prev, visibleIds: [] }));
    }

    void (async () => {
      try {
        const page = await listNotifications({
          before: null,
          limit: 40,
          priorities: notificationsRequestFilter.priorities,
          types: notificationsRequestFilter.types,
          query: notificationsRequestFilter.query,
          semantic: notificationsRequestFilter.semantic,
          createdAfter: notificationsRequestFilter.timeRange?.createdAfter,
          createdBefore: notificationsRequestFilter.timeRange?.createdBefore,
          dataFilter: notificationsRequestFilter.dataFilter,
          historyEndpoint: historyEndpoint(notificationsRequestFilter),
          signal: controller.signal,
        });
        if (controller.signal.aborted || notificationsListRequestRef.current !== requestId) return;
        notificationsLoadedFilterRef.current = notificationsRequestFilter;
        markToposyncPerformance("notifications-page-loaded", {
          page: "initial",
          count: page.notifications?.length ?? 0,
          hasMore: page.next_cursor != null,
        });
        setNotificationsState((prev) =>
          mergeNotificationPage(prev, page.notifications ?? [], {
            replaceVisible: true,
            filter: notificationsRequestFilter,
            ranked: page.search?.mode === "semantic_visual" || page.search?.mode === "semantic_text",
            resolvedOnServer: Boolean((notificationsRequestFilter.timeRange && notificationsRequestFilter.query.trim()) || page.search?.time_range || page.search?.reason === "installation_timezone_required"),
          }),
        );
        setNotificationsSearchStatus(page.search);
        setNotificationsCursor(page.next_cursor ?? null);
        setNotificationsHasMore(page.next_cursor != null);
      } catch (err) {
        if (isAbortError(err) || controller.signal.aborted || notificationsListRequestRef.current !== requestId) return;
        setNotificationsError(true);
        setNotificationsHasMore(false);
        console.error("Failed to load notifications", err);
      } finally {
        if (notificationsListAbortRef.current === controller) notificationsListAbortRef.current = null;
        if (!controller.signal.aborted && notificationsListRequestRef.current === requestId) setNotificationsLoading(false);
      }
    })();

    return () => {
      controller.abort();
    };
  }, [abortNotificationListRequests, backendAvailable, mainViewportReady, notificationsRequestFilter, notificationHistoryFilters, allExtensionsLoaded, notificationsSyncRevision]);

  useEffect(() => {
    if (scopedHistory) {
      const loaded = notificationsLoadedFilterRef.current;
      if (!loaded || !notificationFiltersEqual(loaded, notificationsFilter)) return;
      if (!notifications.some(item => item.id === activeNotificationId)) setActiveNotificationId(notifications[0]?.id ?? null);
      return;
    }
    if (activeNotificationId && (notificationsState.byId[activeNotificationId] || historySource?.id === activeNotificationId)) return;
    if (notifications.length > 0) {
      setActiveNotificationId(notifications[0].id);
      return;
    }
    if (activeNotificationId) setActiveNotificationId(null);
  }, [activeNotificationId, historySource, notifications, notificationsState.byId, scopedHistory, notificationsFilter]);

  useEffect(() => {
    if (!backendAvailable || firstSpacePending) return;

    let closed = false;
    // This global stream is intentionally separate from the selected-notification stream below.
    // The list/cache must keep receiving global realtime updates while details track one item.
    const es = new EventSource(resolveToposyncUrl("/api/notifications/stream"));
    const clearHistory = () => {
      abortNotificationListRequests();
      activeNotificationFetchAbortRef.current?.abort();
      activeNotificationRefreshAbortRef.current?.abort();
      historySourceRead.current?.abort();
      activeImageSessionRef.current?.clear();
      setNotificationsState({ byId: {}, visibleIds: [] });
      setHistorySource(null);
      setActiveNotificationId(null);
    };
    const notifyActivity = () => window.dispatchEvent(new Event("toposync:activity-update"));
    const activityChanged = () => { clearHistory(); resync(); notifyActivity(); };
    window.addEventListener("toposync:activity-changed", activityChanged);
    let refreshTimer: ReturnType<typeof setTimeout> | undefined;
    const resync = (force = true) => {
      if (closed) return;
      const mode = notificationHistoryRefreshMode(notificationsFilterRef.current, notificationsResolvedOnServerRef.current);
      if (mode === "manual") { setNotificationsHistoryChanged(true); return; }
      if (!force && mode === "none") return;
      if (refreshTimer !== undefined) return;
      refreshTimer = setTimeout(() => {
        refreshTimer = undefined;
        if (!closed && notificationHistoryRefreshMode(notificationsFilterRef.current, notificationsResolvedOnServerRef.current) !== "manual") {
          setNotificationsSyncRevision(value => value + 1);
        }
      }, 500);
    };
    es.onopen = () => { resync(); notifyActivity(); };
    es.onmessage = (ev) => {
      try {
        const parsed = JSON.parse(ev.data ?? "{}") as { op?: string; notification?: Notification };
        if (parsed.op === "resync" || parsed.op === "invalidate") { activityChanged(); return; }
        const op = parsed.op === "update" ? "update" : "insert";
        const notif = parsed.notification;
        if (!notif || typeof notif.id !== "string") return;
        upsertNotification(notif, op);
        if (notif.type === "occurrences.activity") notifyActivity();
        resync(false);

        if (op === "insert") {
          const bucket = notificationPriority(notif);
          setNotificationsCount((prev) => ({
            total: prev.total + 1,
            by_priority: { ...prev.by_priority, [bucket]: prev.by_priority[bucket] + 1 },
            unread_total: prev.unread_total + 1,
            unread_by_priority: {
              ...prev.unread_by_priority,
              [bucket]: prev.unread_by_priority[bucket] + 1,
            },
          }));

          const now = Date.now();
          const idle = now - lastUserInteractionTsRef.current > 12_000;
          const allowAuto = !notificationDetailsOpenRef.current && (!hasManualNotificationSelectionRef.current || idle);
          if (allowAuto && !notificationsFilterRef.current.automaticRuleId && !notificationsFilterRef.current.dataFilter?.["@pipeline_name"]) setActiveNotificationId(notif.id);
        }
      } catch (err) {
        console.warn("Failed to parse notifications SSE", err);
      }
    };
    es.onerror = (err) => {
      if (closed) return;
      clearHistory();
      console.warn("Notifications SSE error", err);
    };

    return () => {
      closed = true;
      clearTimeout(refreshTimer);
      window.removeEventListener("toposync:activity-changed", activityChanged);
      es.close();
    };
  }, [backendAvailable, firstSpacePending, upsertNotification, abortNotificationListRequests]);

  useEffect(() => {
    if (!backendAvailable) return;
    if (!activeNotificationId) return;

    let closed = false;
    const imageSession = createEphemeralImageSession(activeNotificationId, (lease) => {
      if (!closed) setActiveImageLease(lease);
    });
    activeImageSessionRef.current = imageSession;
    activeNotificationFetchAbortRef.current?.abort();
    const controller = new AbortController();
    activeNotificationFetchAbortRef.current = controller;
    let refreshPending = false;
    let refreshRequested = false;
    const refreshSelectedNotification = () => {
      if (closed) return;
      if (refreshPending) { refreshRequested = true; return; }
      refreshPending = true;
      refreshRequested = false;
      void getNotification(activeNotificationId, { signal: controller.signal })
      .then((notif) => {
        if (controller.signal.aborted) return;
        upsertNotification(notif, "update");
      })
      .catch((err) => {
        if (isAbortError(err)) return;
        console.warn("Failed to fetch active notification", err);
      })
      .finally(() => {
        refreshPending = false;
        if (activeNotificationFetchAbortRef.current === controller) activeNotificationFetchAbortRef.current = null;
        if (refreshRequested) refreshSelectedNotification();
      });
    };
    refreshSelectedNotification();

    // Keep this selected-notification stream separate from the global list stream above.
    // Changing selection should only replace this stream, not the global notification stream.
    const es = new EventSource(resolveToposyncUrl(`/api/notifications/${encodeURIComponent(activeNotificationId)}/stream?include_ephemeral_image=true`));
    // Reconnect/open never restores the previous image, even for the same capture.
    es.onopen = () => { if (!closed) imageSession.clear(); };
    es.onmessage = (ev) => {
      if (closed) return;
      try {
        if (typeof ev.data !== "string" || ev.data.length > 512 * 1024) { imageSession.clear(); refreshSelectedNotification(); return; }
        const parsed = JSON.parse(ev.data ?? "{}") as { op?: string; notification?: Notification };
        if (parsed.op === "invalidate") {
          imageSession.clear();
          window.dispatchEvent(new Event("toposync:activity-changed"));
          return;
        }
        if (parsed.op === "resync") { imageSession.clear(); refreshSelectedNotification(); return; }
        const op = parsed.op === "update" ? "update" : "insert";
        const notif = parsed.notification;
        if (!notif || typeof notif.id !== "string" || notif.id !== activeNotificationId) { imageSession.clear(); return; }
        imageSession.receive(notif);
        upsertNotification(notif, op);
      } catch (err) {
        imageSession.clear();
        console.warn("Failed to parse notification detail SSE");
      }
    };
    es.onerror = (err) => {
      if (closed) return;
      imageSession.clear();
      console.warn("Notification detail SSE error", err);
    };

    return () => {
      controller.abort();
      closed = true;
      imageSession.dispose();
      if (activeImageSessionRef.current === imageSession) activeImageSessionRef.current = null;
      setActiveImageLease((current) => current?.notificationId === activeNotificationId ? null : current);
      es.close();
    };
  }, [activeNotificationId, backendAvailable, upsertNotification]);

  useEffect(() => {
    if (!backendAvailable) return;
    if (!activeNotificationId) return;
    if (!activeNotificationIsOpenRealtime) return;

    const refreshActiveNotification = () => {
      activeNotificationRefreshAbortRef.current?.abort();
      const controller = new AbortController();
      activeNotificationRefreshAbortRef.current = controller;
      void getNotification(activeNotificationId, { signal: controller.signal })
        .then((notif) => {
          if (controller.signal.aborted) return;
          upsertNotification(notif, "update");
        })
        .catch((err) => {
          if (isAbortError(err)) return;
          console.warn("Failed to refresh active notification", err);
        })
        .finally(() => {
          if (activeNotificationRefreshAbortRef.current === controller) activeNotificationRefreshAbortRef.current = null;
        });
    };

    const handle = window.setInterval(refreshActiveNotification, 2500);
    return () => {
      window.clearInterval(handle);
      activeNotificationRefreshAbortRef.current?.abort();
      activeNotificationRefreshAbortRef.current = null;
    };
  }, [activeNotificationId, activeNotificationIsOpenRealtime, backendAvailable, upsertNotification]);

  const moveHistory = useCallback((direction: "undo" | "redo") => {
    if (screen !== "editor" || !session.canEdit(generation)) return;
    const snapshot = drawingHistory.move(direction, session.current);
    if (snapshot) session.restore(snapshot);
  }, [screen, session, generation, drawingHistory]);
  const undo = useCallback(() => moveHistory("undo"), [moveHistory]);
  const redo = useCallback(() => moveHistory("redo"), [moveHistory]);

  const updateInstallationTimezone = useCallback(async (timezone: string | null): Promise<void> => {
    const saved = await setInstallationTimezone(timezone);
    setSettings((previous) => ({ ...previous, core: { ...previous.core, timezone: saved.timezone } }));
  }, []);

  const updateExtensionSettings = useCallback(
    async (extensionId: string, patch: Record<string, unknown>): Promise<Record<string, unknown>> => {
      if (!backendAvailable) {
        const current = settings.extensions?.[extensionId] ?? {};
        const merged = { ...current, ...(patch ?? {}) };
        setSettings((prev) => ({ ...prev, extensions: { ...prev.extensions, [extensionId]: merged } }));
        return merged;
      }

      const next = await patchExtensionSettings(extensionId, patch);
      setSettings((prev) => ({ ...prev, extensions: { ...prev.extensions, [extensionId]: next } }));
      return next;
    },
    [backendAvailable, settings.extensions],
  );

  const createElement = useCallback(
    (typeId: string, init: Partial<Omit<CompositionElement, "id" | "type">> = {}): string | null => {
      const def = elementTypesById[typeId];
      if (!def || !session.canEdit(generation)) return null;

      const id = newId();
      const prev = session.current;
      drawingHistory.record(prev);
      const idx = prev.elements.length;
      const col = idx % 4;
      const row = Math.floor(idx / 4);

      const base: CompositionElement = {
        id,
        type: typeId,
        name: resolveLocalizedString(def.name),
        position: { x: (col - 1.5) * 1.3, y: 0, z: (row - 1.5) * 1.3 },
        rotation: { x: 0, y: 0, z: 0 },
        props: { ...(def.defaultProps ?? {}) },
      };

      const next: CompositionElement = {
        ...base,
        ...init,
        position: { ...base.position, ...(init.position ?? {}) },
        rotation: { ...base.rotation, ...(init.rotation ?? {}) },
        props: { ...base.props, ...(init.props ?? {}) },
      };

      session.edit({ ...prev, elements: [...prev.elements, next] });
      return id;
    },
    [elementTypesById, drawingHistory, generation, session],
  );

  const setInitialViewArea = useCallback((id: string | null) => {
    if (!canEditComposition || !session.canEdit(generation)) return;
    const current = session.current;
    if (id && !resolveInitialViewArea(id, current.elements, elementTypesById)) return;
    const meta = { ...current.meta };
    if (id) meta.initial_view_area_id = id;
    else delete meta.initial_view_area_id;
    drawingHistory.record(current);
    session.edit({ ...current, meta });
  }, [canEditComposition, drawingHistory, elementTypesById, generation, session]);

  const changeElements = useCallback((change: (elements: CompositionElement[]) => CompositionElement[]) => {
    if (!session.canEdit(generation)) return;
    const current = session.current;
    const elements = change(current.elements);
    if (elements === current.elements) return;
    drawingHistory.record(current);
    const initialId = current.meta?.initial_view_area_id;
    if (initialId && elements.length < current.elements.length && !elements.some(element => element.id === initialId)) {
      const meta = { ...current.meta };
      delete meta.initial_view_area_id;
      session.edit({ ...current, elements, meta });
    } else {
      session.edit({ ...current, elements });
    }
  }, [drawingHistory, generation, session]);

  const updateElement = useCallback((elementId: string, patch: CompositionElementPatch) => {
    changeElements(items => items.map(item => item.id === elementId ? mergeElement(item, patch) : item));
  }, [changeElements]);

  const removeElement = useCallback((elementId: string) => {
    changeElements(items => items.filter(item => item.id !== elementId));
  }, [changeElements]);

  const reorderElements = useCallback((next: CompositionElement[]) => {
    changeElements(current => next.length === current.length && next.every((item, i) => item.id === current[i].id)
      ? current : next);
  }, [changeElements]);

  const createNewComposition = useCallback((name: string) => session.create(name, newId()), [session]);

  const loadMoreNotifications = useCallback(async (): Promise<void> => {
    if (!backendAvailable) return;
    if (notificationsLoading) return;
    if (!notificationsHasMore) return;

    const requestId = notificationsListRequestRef.current;
    const filter = notificationsFilterRef.current;
    notificationsMoreAbortRef.current?.abort();
    const controller = new AbortController();
    notificationsMoreAbortRef.current = controller;
    setNotificationsLoading(true);
    try {
      const page = await listNotifications({
        before: notificationsCursor,
        limit: 40,
        priorities: filter.priorities,
        types: filter.types,
        query: filter.query,
        dataFilter: filter.dataFilter,
        historyEndpoint: historyEndpoint(filter),
        semantic: filter.semantic,
        createdAfter: filter.timeRange?.createdAfter,
        createdBefore: filter.timeRange?.createdBefore,
        signal: controller.signal,
      });
      if (controller.signal.aborted || notificationsListRequestRef.current !== requestId) return;
      markToposyncPerformance("notifications-page-loaded", {
        page: "next",
        count: page.notifications.length,
        hasMore: page.next_cursor != null,
      });
      setNotificationsCursor(page.next_cursor ?? null);
      setNotificationsHasMore(page.next_cursor != null);
      if (page.notifications.length === 0) return;
      setNotificationsState((prev) =>
        mergeNotificationPage(prev, page.notifications, {
          replaceVisible: false,
          filter,
          ranked: page.search?.mode === "semantic_visual" || page.search?.mode === "semantic_text",
          resolvedOnServer: Boolean((filter.timeRange && filter.query.trim()) || page.search?.time_range || page.search?.reason === "installation_timezone_required"),
        }),
      );
    } catch (err) {
      if (isAbortError(err) || controller.signal.aborted || notificationsListRequestRef.current !== requestId) return;
      setNotificationsState(previous => filter.extension ? { byId: {}, visibleIds: [] } : ({ ...previous, visibleIds: [] }));
      setNotificationsHasMore(false);
      setNotificationsCursor(null);
      setNotificationsError(true);
      console.error("Failed to load more notifications", err);
    } finally {
      if (notificationsMoreAbortRef.current === controller) notificationsMoreAbortRef.current = null;
      if (!controller.signal.aborted && notificationsListRequestRef.current === requestId) setNotificationsLoading(false);
    }
  }, [backendAvailable, notificationsCursor, notificationsHasMore, notificationsLoading, notificationHistoryFilters]);

  const markNotificationsAsViewed = useCallback(() => {
    if (!backendAvailable) return;
    if (markNotificationsViewedInFlightRef.current) return;

    const promise = (async () => {
      try {
        const count = await markNotificationsViewed();
        setNotificationsCount(count);
      } catch (err) {
        console.error("Failed to mark notifications viewed", err);
      } finally {
        markNotificationsViewedInFlightRef.current = null;
      }
    })();

    markNotificationsViewedInFlightRef.current = promise;
  }, [backendAvailable]);

  const selectNotification = useCallback((notificationId: string) => {
    setHistorySource(previous => previous?.id === notificationId ? previous : null);
    setActiveNotificationId(notificationId);
    setRequestedFrame({ compositionId: session.current.id, notificationId });
    hasManualNotificationSelectionRef.current = true;
    lastUserInteractionTsRef.current = Date.now();
  }, [session]);

  const openHistoryNotification = useCallback(async (id: string) => {
    const notification = await getNotification(id);
    if (notification.id !== id) throw new Error("Unexpected notification response");
    setNotificationsState(previous => ({ ...previous,
      byId: { ...previous.byId, [id]: withoutEphemeralImage(notification) },
    }));
    selectNotification(id);
    setHistorySource({ id, notification: withoutEphemeralImage(notification) });
  }, [selectNotification]);

  const markMainViewportReady = useCallback(() => {
    if (!mainViewportReadyMarkedRef.current) {
      mainViewportReadyMarkedRef.current = true;
      markToposyncPerformance("first-viewport-mounted", {
        compositionId: session.current.id,
        elements: session.current.elements.length,
      });
    }
    setMainViewportReady(true);
  }, []);

  const normalizedPathname = useMemo(() => {
    const raw = firstSpacePending ? "/settings" : pathname || "/";
    if (raw.length > 1 && raw.endsWith("/")) return raw.slice(0, -1);
    return raw;
  }, [firstSpacePending, pathname]);

  useLayoutEffect(() => {
    if (firstSpacePending) replace("/settings?panel=__compositions__");
    else if (pathname === "/settings" && new URLSearchParams(search).get("panel") === "__automatic__") {
      replace("/settings/pipelines");
    }
  }, [pathname, search, firstSpacePending]);

  const collectionPanels = Object.values(settingsPanelsById).filter(panel => panel.standalone && panel.managesOwnPersistence);
  const collection = collectionPanels.find(panel => collectionPath(panel.id) === normalizedPathname);
  const collectionSessions = useMemo(() => new Map<string, Map<string, unknown>>(), [authMode, authUser?.id]);
  if (collection && !collectionSessions.has(collection.id)) collectionSessions.set(collection.id, new Map());
  const collectionReturn = useRef("/");
  const openCollection = (id: string) => {
    collectionReturn.current = normalizedPathname;
    if (normalizedPathname === "/settings" && new URLSearchParams(location.search).has("panel")) replace(collectionPath(id));
    else navigate(collectionPath(id));
  };
  const scopedPageLoaded = !scopedHistory || Boolean(notificationsLoadedFilterRef.current &&
    notificationFiltersEqual(notificationsLoadedFilterRef.current, notificationsFilter));
  const visibleHistory = scopedPageLoaded ? notifications : [];
  const selectedInScope = !scopedHistory || visibleHistory.some(item => item.id === activeNotificationId);
  const lastNonSettingsPathRef = useRef<string>("/");
  useEffect(() => {
    if (screen === "main" && !normalizedPathname.startsWith("/settings") && !normalizedPathname.startsWith("/collections/") && !scopedHistory) lastNonSettingsPathRef.current = normalizedPathname;
  }, [normalizedPathname, screen, scopedHistory]);

  const cameraPanel = Object.values(settingsPanelsById).find(panel => panel.emptyCompositionAction === "camera");
  const canOpenToolSettings = useCallback((id: string) => Boolean(settingsPanelsById[id]) &&
    (editorAccess?.settings_panels.includes(id) ?? canConfigure), [settingsPanelsById, editorAccess, canConfigure]);
  const cameraSettings = cameraPanel && canOpenToolSettings(cameraPanel.id) ? cameraPanel : undefined;
  const noCameras = cameraSettings?.hasDevices?.(settings.extensions?.[cameraSettings.id] ?? {}) === false;
  const streamingPanel = settingsPanelsById["com.toposync.streaming"];
  const videoSetupPanel = noCameras ? cameraSettings
    : streamingPanel && canOpenToolSettings(streamingPanel.id) ? streamingPanel : cameraSettings;
  const addCamera = cameraSettings && noCameras
    ? () => navigate("/settings?" + new URLSearchParams({ panel: cameraSettings.id, section: "add" }))
    : undefined;
  const openSettings = useCallback(() => navigate("/settings"), []);
  const openPipelinesSettings = useCallback(() => navigate("/settings/pipelines"), []);
  const openProcessingServersSettings = useCallback(() => navigate("/settings/processing-servers"), []);
  const openAccessSettings = useCallback(() => navigate("/settings/access"), []);
  const editorActive = screen === "editor" && !scopedHistory && !normalizedPathname.startsWith("/settings") &&
    !normalizedPathname.startsWith("/collections/") && !normalizedPathname.startsWith("/streams/debug");
  const openToolSettings = useCallback(async (panel: string, params: Record<string, string>) => {
    if (!canOpenToolSettings(panel)) throw new Error("settings_panel_unavailable");
    await session.confirm();
    setEditorInitialToolId(undefined);
    setEditorInitialToolResourceId(undefined);
    // The router publishes synchronously. Keep this editor mounted before it does.
    toolSettingsOpen.current = true;
    navigate("/settings?" + new URLSearchParams({ ...params, panel }));
  }, [canOpenToolSettings, session]);
  const openCompositionEditorFromSettings = useCallback((elementId?: string, initialAction?: string, toolId?: string, toolResourceId?: string) => {
    if (!canEditComposition) return;
    if (!toolSettingsOpen.current) {
      const query = new URLSearchParams(window.location.search);
      const retained = new URLSearchParams();
      for (const key of ["panel", "camera_id", "source_id", "section", "return_composition_id", "return_element_id", "return_tool_id"]) {
        const value = query.get(key);
        if (value) retained.set(key, value);
      }
      editorReturnPath.current = normalizedPathname + (retained.size ? "?" + retained : "");
    }
    setEditorReturnElementId(elementId ?? null);
    setEditorInitialToolId(toolId);
    setEditorInitialToolResourceId(toolResourceId);
    setEditorInitialAction(initialAction);
    setScreen("editor");
    replace("/");
  }, [normalizedPathname, canEditComposition]);

  useEffect(() => {
    if (normalizedPathname.startsWith("/settings")) {
      setEditorReturnElementId(null);
      setEditorInitialAction(undefined);
    } else if (editorActive) toolSettingsOpen.current = false;
  }, [normalizedPathname, editorActive]);

  const createFirstSpace = useCallback(async (name: string) => {
    try {
      const created = await session.createFirst(name);
      editorReturnPath.current = null;
      // Leave the guarded route after React has committed the completed profile.
      firstSpaceCreated.current = true;
      setFirstSpacePending(false);
      setScreen(canEditComposition ? "editor" : "main");
      return created;
    } catch (error) {
      if (error instanceof FirstSpaceConflict) setFirstSpacePending(false);
      throw error;
    }
  }, [session, canEditComposition]);

  useLayoutEffect(() => {
    if (firstSpacePending || !firstSpaceCreated.current) return;
    firstSpaceCreated.current = false;
    replace("/");
  }, [firstSpacePending]);

  const returnFromHistory = useCallback(() => {
    if (!pipelineName) return replace("/?notices=1");
    const query = new URLSearchParams(search);
    const retained = new URLSearchParams({ review: "1" });
    for (const key of ["return_panel", "camera_id", "source_id"]) {
      const value = query.get(key);
      if (value) retained.set(key, value);
    }
    replace(`/settings/pipelines/${encodeURIComponent(pipelineName)}?${retained}`);
  }, [pipelineName, search]);
  const closeSettings = useCallback(() => {
    replace(lastNonSettingsPathRef.current || "/");
  }, []);

  const closeSettingsChild = useCallback(() => {
    const prev = getPreviousPathname();
    if (prev && prev.startsWith("/settings")) {
      window.history.back();
      return;
    }
    replace("/settings");
  }, []);

  if (!compositionLoaded) return <div className="main2dCenterHint" role="status">{i18n.t("core.ui.loading")}</div>;
  if (!backendAvailable && canConfigure && (normalizedPathname === "/" || normalizedPathname === "/settings")) {
    return <div className="main2dCenterHint"><div className="card">
      <p role="alert">{i18n.t("core.ui.settings.backend_offline_title")}</p>
      <button className="primaryButton" type="button" onClick={() => window.location.reload()}>{i18n.t("core.actions.retry")}</button>
      {authUser && <button className="chipButton" type="button" onClick={() => void onLogout()}>{i18n.t("core.actions.sign_out")}</button>}
    </div></div>;
  }

  return (
    <StreamingAvailabilityContext.Provider value={streamingAvailability}>
    <ActivityMapElementTypes.Provider value={elementTypesById}>
    <ConfigurationNotice key={authUser?.id ?? authMode} />
    <ExtensionActivationNotice {...notice} />
    <div className="appShell" tabIndex={-1}>
      <FileDropNotice key={`file-drop:${authUser?.id ?? authMode}`} />
      <AccountNotice key={`account:${authUser?.id ?? authMode}`} userId={authUser?.id ?? "local"}
        suspended={suspendedActivities && !firstSpacePending && screen === "main" && normalizedPathname === "/"} />
      <CompositionSaveNotice session={session} />
      {normalizedPathname.startsWith("/collections/") ? (
        <main className="collectionPage">
          <header className="collectionHeader">
            <button type="button" className="iconButton" aria-label={i18n.t("core.actions.back")} onClick={() => {
              const entry = collection && collectionSessions.get(collection.id)?.get("activeHistoryEntry");
              if ((entry && window.history.state?.collectionEntry === entry) || getPreviousPathname() === collectionReturn.current) window.history.back();
              else replace(collectionReturn.current);
            }}><Icon name="chevron-left" /></button>
            {collection && <h1>{resolveLocalizedString(collection.name)}</h1>}
          </header>
          {collection ? collection.render({
            i18n, api: host.api, collectionSession: collectionSessions.get(collection.id), settings: settings.extensions?.[collection.id] ?? {},
            updateSettings: patch => { void updateExtensionSettings(collection.id, patch); },
          }) : <p role="status">{allExtensionsLoaded ? i18n.t("core.ui.collection_unavailable") : i18n.t("core.ui.loading")}</p>}
        </main>
      ) : normalizedPathname.startsWith("/streams/debug") ? (
        <StreamingAvailabilityBoundary><StreamTransportDebugScreen /></StreamingAvailabilityBoundary>
      ) : normalizedPathname.startsWith("/settings/pipelines") ? (
        <PipelinesScreen
          onClose={closeSettingsChild}
          onOpenProcessingServers={serverId => serverId
            ? navigate("/settings/processing-servers?" + new URLSearchParams({ server: serverId }))
            : openProcessingServersSettings()}
          operatorPanels={pipelineOperatorPanelsByOperatorId}
          reviewPanels={Object.values(pipelineReviewPanels)}
          notificationDetailPanels={Object.values(notificationDetailPanelsById)}
          assistants={Object.values(settingsPanelsById).filter(panel => panel.pipelineAssistant)}
        />
      ) : normalizedPathname.startsWith("/settings/processing-servers") ? (
        <ProcessingServersScreen
          onClose={closeSettingsChild}
          canManageProvisioning={Boolean(authMode === "bypass" || (authUser && (authUser.role === "owner" || authUser.role === "admin")))}
        />
      ) : normalizedPathname.startsWith("/settings/access") ? (
        <AccessScreen
          authUser={authUser}
          authMode={authMode}
          onClose={closeSettingsChild}
          onLogout={onLogout}
          listAccessUsers={listAccessUsers}
          createAccessUser={createAccessUser}
          startAccessUserPairing={startAccessUserPairing}
          patchAccessUser={patchAccessUser}
          deleteAccessUser={deleteAccessUser}
        />
      ) : normalizedPathname.startsWith("/settings") ? (
        <SettingsScreen
          firstSpacePending={firstSpacePending}
          canManageSpaces={canManageSpaces ?? canConfigure}
          canEditComposition={canEditComposition}
          onOpenCollection={openCollection}
          backendAvailable={backendAvailable}
          api={host.api}
          wallHeightPreset={wallHeightPreset}
          ghostWalls={ghostWalls}
          graphicsQuality={graphicsQuality}
          onSetWallHeightPreset={setWallHeightPreset}
          onSetGhostWalls={setGhostWalls}
          onSetGraphicsQuality={setGraphicsQuality}
          renderViews={Object.values(renderViewsById)}
          renderViewSettings={renderViewSettings}
          onPatchRenderViewSettings={patchRenderViewSettings}
          panels={Object.values(settingsPanelsById)}
          themes={themeOptions}
          themeId={themeId}
          onSetThemeId={setThemeId}
          viewport3dBackground={viewport3dBackground}
          onSetViewport3dBackground={setViewport3dBackground}
          settings={settings}
          onPatchExtensionSettings={updateExtensionSettings}
          onSetInstallationTimezone={updateInstallationTimezone}
          extensionActivationDiagnostics={extensionActivationDiagnostics}
          onOpenPipelines={openPipelinesSettings}
          onOpenProcessingServers={openProcessingServersSettings}
          onOpenAccess={openAccessSettings}
          compositions={compositionLabels}
          activeCompositionId={activeCompositionId}
          onActivateComposition={session.activate}
          onCreateComposition={firstSpacePending ? createFirstSpace : createNewComposition}
          onRenameComposition={session.rename}
          onDeleteComposition={session.remove}
          onOpenCompositionEditor={openCompositionEditorFromSettings}
          canManageAccess={Boolean(authMode === "bypass" || (authUser && (authUser.role === "owner" || authUser.role === "admin")))}
          authUser={authUser}
          onLogout={onLogout}
          onClose={closeSettings}
        />
      ) : screen === "main" || scopedHistory ? (
        <MainScreen key={scopedHistory ? pathname : "main"}
          onReturnFromHistory={scopedHistory ? returnFromHistory : undefined}
          collectionButtons={collectionPanels.map(panel => <button key={panel.id} className="iconButton" type="button"
            title={resolveLocalizedString(panel.name)} aria-label={resolveLocalizedString(panel.name)} onClick={() => openCollection(panel.id)}>
            <Icon name={panel.icon ?? "images"} />
          </button>)}
          compositionName={compositionLabel}
          georeference={composition.meta?.georeference}
          initialViewBounds={initialViewArea?.bounds}
          hasRequestedFrame={hasRequestedFrame || Boolean(scopedHistory)}
          compositions={compositionLabels}
          activeCompositionId={activeCompositionId}
          compositionLoaded={compositionLoaded}
          criticalExtensionsLoaded={criticalExtensionsLoaded}
          allExtensionsLoaded={allExtensionsLoaded}
          elements={composition.elements}
          elementTypesById={elementTypesById}
          viewSettings={viewSettings}
          notificationRenderers={notificationRenderers}
          notificationHistoryFilters={Object.values(notificationHistoryFilters)}
          historyAssistants={Object.values(historyAssistants)}
          historyRequest={historyRequest}
          onHistoryRequestHandled={() => setHistoryRequest(null)}
          onOpenHistoryNotification={openHistoryNotification}
          notificationsError={notificationsError}
          notificationDetailPanels={Object.values(notificationDetailPanelsById)}
          notifications={visibleHistory}
          notificationsCount={notificationsCount}
          notificationsHasMore={notificationsHasMore}
          notificationsFilter={notificationsFilter}
          notificationsSearchStatus={notificationsSearchStatus}
          notificationsHistoryChanged={notificationsHistoryChanged}
          activeNotificationId={activeNotificationId}
          activeNotification={selectedInScope ? activeNotification : null}
          notificationsLoading={notificationsLoading || !scopedPageLoaded && !notificationsError}
          renderViews={Object.values(renderViewsById)}
          onNotificationsFilterChange={next => { if (!scopedHistory) setNotificationsFilter(next); }}
          onNotificationsSearchRefresh={() => {
            const next = { ...notificationsFilter, timeRange: resolveNotificationPeriod(notificationsFilter.period) };
            if (!scopedHistory) setNotificationsFilter(next);
            setNotificationsRequestFilter(next);
          }}
          onSelectNotification={selectNotification}
          onNotificationDetailsOpenChange={setNotificationDetailsOpen}
          onLoadMoreNotifications={loadMoreNotifications}
          onNotificationsViewed={markNotificationsAsViewed}
          api={host.api}
          updateElement={updateElement}
          geographicView={geographicView}
          canManageSpaces={canManageSpaces ?? canConfigure}
          canEditComposition={canEditComposition}
          onAddCamera={addCamera}
          videoSetup={videoSetupPanel ? {
            label: addCamera ? i18n.t("core.ui.empty.camera") : resolveLocalizedString(videoSetupPanel.name),
            open: addCamera ?? (() => navigate("/settings?panel=" + encodeURIComponent(videoSetupPanel.id))),
          } : undefined}
          onEditComposition={(initialAction, elementId, toolId) => {
            if (!canEditComposition) return;
            setEditorInitialToolId(toolId);
            setEditorInitialToolResourceId(undefined);
            editorReturnPath.current = null;
            setEditorReturnElementId(elementId ?? null);
            setEditorInitialAction(initialAction);
            setScreen("editor");
          }}
          onOpenPipelines={openPipelinesSettings}
          onOpenSettings={openSettings}
          onRefreshCompositions={session.refresh}
          onActivateComposition={session.activate}
          onCreateComposition={createNewComposition}
          onRenameComposition={session.rename}
          onDeleteComposition={session.remove}
          onViewportReady={markMainViewportReady}
        />
      ) : null}
      {(editorActive || (screen === "editor" && toolSettingsOpen.current)) && (
        <div style={{ display: editorActive ? "contents" : "none" }}>
          <CompositionEditorScreen
            canManageSpaces={canManageSpaces ?? canConfigure}
            editorActive={editorActive}
            canOpenToolSettings={canOpenToolSettings}
            onOpenToolSettings={openToolSettings}
            initialToolResourceId={editorInitialToolResourceId}
            elementEditorPanels={Object.values(elementEditorPanels)}
            initialEditingElementId={editorReturnElementId}
            initialToolId={editorInitialToolId}
            initialEditingAction={editorInitialAction}
            activeNotification={activeNotification}
            notificationRenderers={notificationRenderers}
            georeference={composition.meta?.georeference}
            initialViewArea={initialViewArea?.element}
            onSetInitialViewArea={canEditComposition ? setInitialViewArea : undefined}
            compositionSession={generation}
            transitionPending={transitionPending || saveState === "uncertain"}
            onSaveGeoreference={(georeference, expected) => session.patchPosition(georeference, expected, drawingHistory.record)}
            compositionName={compositionLabel}
            compositions={compositionLabels}
            activeCompositionId={activeCompositionId}
            elements={composition.elements}
            elementTypesById={elementTypesById}
            api={host.api}
            fileDropHandlers={fileDropHandlers}
            createElement={createElement}
            editorTools={Object.values(editorToolsById)}
            updateElement={updateElement}
            reorderElements={reorderElements}
            removeElement={removeElement}
            onBeginUndoGroup={drawingHistory.begin}
            onEndUndoGroup={drawingHistory.end}
            onUndo={undo}
            onRedo={redo}
            onExit={() => {
              setEditorReturnElementId(null);
              setEditorInitialAction(undefined);
              setScreen("main");
              if (editorReturnPath.current) replace(editorReturnPath.current);
              setEditorInitialToolId(undefined);
              setEditorInitialToolResourceId(undefined);
              editorReturnPath.current = null;
            }}
            onOpenSettings={openSettings}
            onRefreshCompositions={session.refresh}
            onActivateComposition={session.activate}
            onCreateComposition={createNewComposition}
            onRenameComposition={session.rename}
            onDeleteComposition={session.remove}
          />
        </div>
      )}
    </div>
    </ActivityMapElementTypes.Provider>
    </StreamingAvailabilityContext.Provider>
  );
}
