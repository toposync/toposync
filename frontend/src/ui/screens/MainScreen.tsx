import type { GeographicView } from "../geographic/GeographicMap";
import { notificationSources } from "../streams/notificationStreams";
import { StreamingAvailabilityContext } from "../streams/StreamingAvailability";
import React, { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import type {
  BoundsXZ,
  CompositionElement,
  CompositionElementPatch,
  ElementType,
  HostApi,
  Notification,
  NotificationRenderer,
  NotificationDetailPanel,
  NotificationHistoryFilter,
  NotificationHistoryAssistant,
  RenderViewDefinition,
  ViewSettings,
} from "@toposync/plugin-api";

import {
  isAbortError,
  listStreamingCameraLiveViews,
  type Composition,
  type CompositionSummary,
  type NotificationsCount,
  type ReadableNotification,
  type StreamingCameraLiveView,
} from "../../util/api";
import { i18n, resolveLocalizedString } from "../../util/i18n";

import { Modal } from "../Modal";
import { CompositionSelectorModal } from "../CompositionSelectorModal";
import { FullscreenImageViewer, requestFullscreenImageViewer, type FullscreenImageViewerItem } from "../FullscreenImageViewer";
import { Icon } from "../Icon";
import { Viewport3D } from "../Viewport3D";
import { MainViewport2D } from "../main2d/MainViewport2D";
import { MainViewportVector2D } from "../main2d/MainViewportVector2D";
import {
  notificationImageItems,
  notificationDescription,
  notificationTitle,
  notificationPriority,
  notificationThumbnailUrl,
  renderNotificationSpatialStatus,
  type NotificationImageItem,
} from "../notifications/pipelinesNotifications";
import { HistoryLocationFilter, useHistoryLocationOptions } from "../notifications/HistoryLocationFilter";
import type { OutsideNotifications } from "../notifications/useOutsideNotifications";
import { notificationLines } from "../notifications/notificationGroups";
import { PreviewImage, previewUrl } from "../activity/PreviewImage";
import { PeriodControl } from "../activity/PeriodControl";
import { SpatialActivityButton, SpatialActivityProvider } from "../activity/SpatialActivity";
import { CaptureBrowser, type CaptureReadingState } from "../activity/CaptureBrowser";
import { LiveCaptures } from "../activity/LiveCaptures";
import { NotificationSpacePreview } from "../notifications/NotificationSpacePreview";
import { ActivitySelection } from "../notifications/ActivityView";
import type { MetricsReadingState } from "./pipelines/ActivityMetrics";
import "../activity/activityNavigation.css";
import { HistoryPeriodFilter } from "../notifications/HistoryPeriodFilter";
import { activityNow, defaultNotificationPeriod, formatCustomPeriod, isLivePeriod, periodFromSeconds, resolveNotificationPeriod, type NotificationPeriod, type NotificationTimeRange } from "../../util/notificationPeriod";
import { VisualHistoryPreparation } from "../notifications/VisualHistoryPreparation";
import { lazyView } from "../../../shared/lazyView";
import { StreamsDashboard, viewText } from "../deferredViews";
import { PipelineInspectionPanel } from "../streams/PipelineInspectionPanel";
import { navigate, replace, usePathname } from "../router";

const MainGeographicViewport = lazyView(() => import("../geographic/MainGeographicViewport").then(module => module.MainGeographicViewport), viewText);
const ActivityMetrics = lazyView(() => import("./pipelines/ActivityMetrics").then(module => module.ActivityMetrics), viewText);

type Props = {
  compositionName: string;
  georeference: unknown;
  initialViewBounds?: BoundsXZ;
  hasRequestedFrame: boolean;
  compositions: CompositionSummary[];
  activeCompositionId: string;
  compositionLoaded: boolean;
  criticalExtensionsLoaded: boolean;
  allExtensionsLoaded: boolean;
  elements: CompositionElement[];
  elementTypesById: Record<string, ElementType>;
  viewSettings: ViewSettings;
  notificationRenderers: NotificationRenderer[];
  notificationDetailPanels?: NotificationDetailPanel[];
  notificationHistoryFilters?: NotificationHistoryFilter[];
  historyAssistants?: NotificationHistoryAssistant[];
  historyRequest?: { selection: { id: string; value: string }; returnToNotification?: string } | null;
  onHistoryRequestHandled: () => void;
  onReturnFromHistory?: () => void;
  onOpenHistoryNotification: (id: string) => Promise<void>;
  notificationsError?: boolean;
  notifications: Notification[];
  notificationsCount: NotificationsCount;
  notificationsHasMore: boolean;
  notificationsFilter: NotificationsFilter;
  notificationsSearchStatus?: import("../../util/api").NotificationSearchStatus;
  notificationsHistoryChanged?: boolean;
  activeNotificationId: string | null;
  activeNotification: Notification | null;
  notificationsLoading: boolean;
  renderViews: RenderViewDefinition[];
  onNotificationsFilterChange: React.Dispatch<React.SetStateAction<NotificationsFilter>>;
  onNotificationsSearchRefresh: () => void;
  onSelectNotification: (notificationId: string, outside?: ReadableNotification) => void;
  onNotificationDetailsOpenChange: (open: boolean) => void;
  onLoadMoreNotifications: () => void;
  onNotificationsViewed: () => void;
  canReadPipelines: boolean;
  canMarkNotificationsViewed: boolean;
  markingNotificationsViewed: boolean;
  notificationsViewedError: boolean;
  notificationsSelectionChanged: boolean;
  onClearNotification: () => void;
  activeNotificationOutsidePeriod: boolean;
  newLiveAlerts: number;
  lastLivePeriod: NotificationPeriod;
  outsideNotifications?: OutsideNotifications;
  ongoingNotifications?: ReadableNotification[];
  ongoingTruncated?: boolean;
  requestedMetrics?: { pipelineName?: string; revision: number } | null;
  api: HostApi;
  updateElement: (elementId: string, patch: CompositionElementPatch) => void;
  geographicView: React.MutableRefObject<GeographicView | null>;
  collectionButtons?: React.ReactNode;
  canEditComposition: boolean;
  canManageSpaces: boolean;
  videoSetup?: { label: string; open: () => void };
  onAddCamera?: () => void;
  onEditComposition: (initialAction?: string, elementId?: string, toolId?: string) => void;
  onOpenPipelines: () => void;
  onOpenSettings: () => void;
  onActivateComposition: (compositionId: string) => Promise<Composition>;
  onRefreshCompositions: () => Promise<void>;
  onCreateComposition: (name: string) => Promise<Composition>;
  onRenameComposition: (compositionId: string, name: string) => Promise<Composition>;
  onDeleteComposition: (compositionId: string) => Promise<void>;
  onViewportReady: () => void;
};

function formatDateTimeShort(locale: string, iso: string | undefined, seconds = false): string | null {
  if (!iso) return null;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return null;
  try {
    return new Intl.DateTimeFormat(locale, { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", second: seconds ? "2-digit" : undefined }).format(d);
  } catch {
    return d.toLocaleString();
  }
}

type NotificationDetailField = {
  technical?: boolean;
  label: string;
  value: string;
};

function asRecord(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  return value as Record<string, unknown>;
}

function asTrimmedString(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function asFiniteNumber(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  return value;
}

function formatDateTimeLong(locale: string, iso: string | undefined): string | null {
  if (!iso) return null;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return null;
  try {
    return new Intl.DateTimeFormat(locale, {
      day: "2-digit",
      month: "2-digit",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    }).format(d);
  } catch {
    return d.toLocaleString();
  }
}

function formatTimestampMillis(locale: string, tsMillis: number | undefined): string | null {
  if (!tsMillis || !Number.isFinite(tsMillis)) return null;
  try {
    return new Intl.DateTimeFormat(locale, {
      day: "2-digit",
      month: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    }).format(new Date(tsMillis));
  } catch {
    return new Date(tsMillis).toLocaleString();
  }
}

function formatDurationVerbose(secondsRaw: unknown, locale: string): string | null {
  const totalSeconds = asFiniteNumber(secondsRaw);
  if (totalSeconds == null || totalSeconds < 0) return null;
  const roundedSeconds = Math.round(totalSeconds * 10) / 10;
  if (roundedSeconds < 60) return `${roundedSeconds.toLocaleString(locale, { maximumFractionDigits: 1 })}s`;
  const seconds = Math.floor(roundedSeconds);
  const mins = Math.floor(seconds / 60);
  const secs = seconds % 60;
  if (mins < 60) return secs > 0 ? `${mins}m ${secs}s` : `${mins}m`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  if (remMins > 0 && secs > 0) return `${hours}h ${remMins}m ${secs}s`;
  if (remMins > 0) return `${hours}h ${remMins}m`;
  return secs > 0 ? `${hours}h ${secs}s` : `${hours}h`;
}

function notificationPayload(notification: Notification): Record<string, unknown> {
  return asRecord(notification.payload);
}

function notificationIsOpenRealtime(notification: Notification | null | undefined): boolean {
  if (!notification) return false;
  const payload = notificationPayload(notification);
  if (payload.source === "pipelines") return false;
  return asTrimmedString(payload.status).toLowerCase() === "open" && payload.realtime === true;
}

function notificationStartedMillis(notification: Notification): number | null {
  const payload = notificationPayload(notification);
  const event = asRecord(payload.event);
  const startedSeconds = asFiniteNumber(event.started_ts);
  if (startedSeconds != null && startedSeconds > 0) return startedSeconds * 1000;
  const createdAt = Date.parse(notification.createdAt ?? "");
  return Number.isFinite(createdAt) && createdAt > 0 ? createdAt : null;
}

function withLiveDuration(notification: Notification, nowMs: number): Notification {
  if (!notificationIsOpenRealtime(notification)) return notification;
  const startedMs = notificationStartedMillis(notification);
  if (startedMs == null) return notification;
  const payload = notificationPayload(notification);
  const event = asRecord(payload.event);
  const previous = asFiniteNumber(event.duration_seconds) ?? 0;
  const durationSeconds = Math.max(previous, (nowMs - startedMs) / 1000);
  return {
    ...notification,
    payload: {
      ...payload,
      event: {
        ...event,
        duration_seconds: durationSeconds,
      },
    },
  };
}

const NOTIFICATIONS_OPEN_STORAGE_KEY = "toposync.notifications_open.v1";
export const NOTIFICATIONS_FILTER_STORAGE_KEY = "toposync.notifications_filter.v2";

export type Priority = "low" | "medium" | "high";
const ALL_PRIORITIES: Priority[] = ["high", "medium", "low"];

export type NotificationsFilter = {
  automaticRuleId?: string;
  period?: NotificationPeriod;
  timeRange?: NotificationTimeRange;
  extension?: { id: string; value: string };
  dataFilter?: Record<string, string>;
  semantic?: boolean | "visual";
  priorities: Priority[];
  types: string[]; // empty array = "all types"
  query: string;
};

export const DEFAULT_NOTIFICATIONS_FILTER: NotificationsFilter = {
  priorities: ["high"],
  types: [],
  query: "",
};

function loadNotificationsOpen(): boolean {
  if (typeof window === "undefined") return true;

  try {
    const raw = localStorage.getItem(NOTIFICATIONS_OPEN_STORAGE_KEY);
    if (raw === "0") return false;
    if (raw === "1") return true;
  } catch {
    // ignore
  }

  try {
    return !window.matchMedia("(max-width: 720px)").matches;
  } catch {
    return true;
  }
}

function shouldAutoCloseNotificationsAfterSelect(): boolean {
  if (typeof window === "undefined") return false;
  try {
    return window.matchMedia("(max-width: 720px)").matches;
  } catch {
    return window.innerWidth <= 720;
  }
}

function initialFilter(): NotificationsFilter {
  const period = defaultNotificationPeriod();
  return { ...DEFAULT_NOTIFICATIONS_FILTER, period, timeRange: resolveNotificationPeriod(period) };
}

export function loadNotificationsFilter(): NotificationsFilter {
  if (typeof window === "undefined") return initialFilter();
  try {
    const raw = localStorage.getItem(NOTIFICATIONS_FILTER_STORAGE_KEY);
    if (!raw) return initialFilter();
    const parsed = JSON.parse(raw) as Partial<NotificationsFilter>;
    const priorities = Array.isArray(parsed.priorities)
      ? parsed.priorities.filter((p): p is Priority => p === "low" || p === "medium" || p === "high")
      : DEFAULT_NOTIFICATIONS_FILTER.priorities;
    const types = Array.isArray(parsed.types) ? parsed.types.filter((t): t is string => typeof t === "string" && t.length > 0) : [];
    const query = typeof parsed.query === "string" ? parsed.query : "";
    let period = defaultNotificationPeriod();
    let timeRange: NotificationTimeRange | undefined = resolveNotificationPeriod(period);
    try {
      if (parsed.period) {
        timeRange = resolveNotificationPeriod(parsed.period);
        period = parsed.period;
      }
    } catch { /* Discard an invalid saved period, never invalid live input. */ }
    return {
      period, timeRange,
      priorities: priorities.length > 0 ? priorities : DEFAULT_NOTIFICATIONS_FILTER.priorities,
      types,
      query,
      extension: parsed.extension && typeof parsed.extension.id === "string" && parsed.extension.id.length <= 256 && typeof parsed.extension.value === "string" && parsed.extension.value.length <= 1024 ? parsed.extension : undefined,
      semantic: parsed.semantic === "visual" ? "visual" : parsed.semantic === true,
      dataFilter: Object.fromEntries(Object.entries(parsed.dataFilter ?? {}).filter(([key, value]) =>
        (key === "camera_id" || key === "area_id") && typeof value === "string" && value.length > 0 && value.length <= 512)),
    };
  } catch {
    return initialFilter();
  }
}

function isFilterRestrictive(filter: NotificationsFilter): boolean {
  if (filter.timeRange && !filter.timeRange.rollingSeconds) return true;
  if (filter.priorities.length < ALL_PRIORITIES.length) return true;
  if (filter.extension) return true;
  if (filter.types.length > 0) return true;
  if (Object.keys(filter.dataFilter ?? {}).length > 0) return true;
  if (filter.query.trim().length > 0) return true;
  return false;
}

const ACTIVITY_MODES = ["captures", "timeline", "metrics"] as const;
type ActivityMode = typeof ACTIVITY_MODES[number];
function isActivityMode(value: string): value is ActivityMode {
  return ACTIVITY_MODES.some(mode => value === mode);
}

type BuiltinRenderMode = ActivityMode | "3d" | "2d" | "vector2d" | "streams" | "camera-live" | "geographic";
type RenderMode = BuiltinRenderMode | string;

const CAMERA_LIVE_BASE_PATH = "/cameras/live";
const RENDER_MODE_STORAGE_KEY = "toposync.render_mode.v1";
const LAST_CAMERA_LIVE_VIEW_STORAGE_KEY = "toposync.streams.last_live_view_id.v1";
const STREAMS_OVERLAY_IDLE_MS = 2500;
const LIVE_VIEWS_REFRESH_MS = 15000;

const BUILTIN_RENDER_MODES = new Set<string>([...ACTIVITY_MODES, "3d", "2d", "vector2d", "streams", "camera-live", "geographic"]);

function isBuiltinRenderMode(value: string): value is BuiltinRenderMode {
  return BUILTIN_RENDER_MODES.has(value);
}

function isLiveCameraRenderMode(value: string): boolean {
  return value === "streams" || value === "camera-live";
}

function normalizePathname(pathname: string): string {
  const raw = String(pathname || "/").trim() || "/";
  if (raw.length > 1 && raw.endsWith("/")) return raw.slice(0, -1);
  return raw;
}

function liveViewIdFromCameraLivePath(pathname: string): string | null {
  const raw = normalizePathname(pathname);
  if (raw === CAMERA_LIVE_BASE_PATH) return "";
  if (!raw.startsWith(`${CAMERA_LIVE_BASE_PATH}/`)) return null;
  const segment = raw.slice(CAMERA_LIVE_BASE_PATH.length + 1).split("/")[0] ?? "";
  if (!segment) return "";
  try {
    return decodeURIComponent(segment).trim();
  } catch {
    return segment.trim();
  }
}

function buildCameraLivePath(liveViewId: string): string {
  const normalized = String(liveViewId || "").trim();
  return normalized ? `${CAMERA_LIVE_BASE_PATH}/${encodeURIComponent(normalized)}` : CAMERA_LIVE_BASE_PATH;
}

function readLastCameraLiveViewId(): string {
  if (typeof window === "undefined") return "";
  try {
    return String(localStorage.getItem(LAST_CAMERA_LIVE_VIEW_STORAGE_KEY) || "").trim();
  } catch {
    return "";
  }
}

function writeLastCameraLiveViewId(liveViewId: string): void {
  if (typeof window === "undefined") return;
  const normalized = String(liveViewId || "").trim();
  if (!normalized) return;
  try {
    localStorage.setItem(LAST_CAMERA_LIVE_VIEW_STORAGE_KEY, normalized);
  } catch {
    // ignore
  }
}

function enabledLiveViewItems(liveViews: StreamingCameraLiveView[]): StreamingCameraLiveView[] {
  return liveViews.filter((item) => item && item.enabled !== false && String(item.id || "").trim());
}

function liveViewDisplayName(liveView: StreamingCameraLiveView | null | undefined, fallback = ""): string {
  if (!liveView) return fallback;
  return String(liveView.name || liveView.camera_id || liveView.id || fallback).trim() || fallback;
}

function errorMessage(error: unknown): string {
  if (error instanceof Error) return error.message;
  return String(error || "");
}

export function MainScreen({
  compositionName,
  georeference,
  initialViewBounds,
  hasRequestedFrame,
  compositions,
  activeCompositionId,
  compositionLoaded,
  criticalExtensionsLoaded,
  allExtensionsLoaded,
  elements,
  elementTypesById,
  viewSettings,
  notificationRenderers,
  notificationDetailPanels = [],
  notificationHistoryFilters = [],
  historyAssistants = [],
  historyRequest,
  onHistoryRequestHandled,
  onReturnFromHistory,
  onOpenHistoryNotification,
  notificationsError = false,
  notifications,
  notificationsCount,
  notificationsHasMore,
  notificationsFilter,
  notificationsSearchStatus,
  notificationsHistoryChanged,
  activeNotificationId,
  activeNotification: activeNotificationRaw,
  notificationsLoading,
  renderViews,
  onNotificationsFilterChange,
  onNotificationsSearchRefresh,
  onSelectNotification,
  onNotificationDetailsOpenChange,
  onLoadMoreNotifications,
  onNotificationsViewed,
  canReadPipelines,
  canMarkNotificationsViewed,
  markingNotificationsViewed,
  notificationsViewedError,
  notificationsSelectionChanged,
  onClearNotification,
  activeNotificationOutsidePeriod,
  newLiveAlerts,
  lastLivePeriod,
  outsideNotifications: outside,
  ongoingNotifications = [],
  ongoingTruncated = false,
  requestedMetrics,
  api,
  updateElement,
  geographicView,
  canEditComposition, canManageSpaces, videoSetup, onAddCamera,
  onEditComposition,
  collectionButtons,
  onOpenPipelines,
  onOpenSettings,
  onActivateComposition,
  onRefreshCompositions,
  onCreateComposition,
  onRenameComposition,
  onDeleteComposition,
  onViewportReady,
}: Props): React.ReactElement {
  const { t, locale } = i18n.useI18n();
  const timeRange = notificationsFilter.timeRange?.rollingSeconds ? undefined : notificationsFilter.timeRange ? {
    timezone: notificationsFilter.timeRange.timezone,
    created_after: notificationsFilter.timeRange.createdAfter, created_before: notificationsFilter.timeRange.createdBefore,
  } : notificationsSearchStatus?.time_range;
  const timezoneRequired = notificationsSearchStatus?.reason === "installation_timezone_required";
  const visualSearchMessage = [
    t("core.ui.notifications.filter.visual_summary", { limit: notificationsSearchStatus?.scope_limit ?? 250 }),
    (notificationsSearchStatus?.pending ?? 0) > 0 ? t("core.ui.notifications.filter.visual_pending", { count: notificationsSearchStatus?.pending }) : "",
    (notificationsSearchStatus?.unavailable_images ?? 0) > 0 ? t("core.ui.notifications.filter.visual_unavailable", { count: notificationsSearchStatus?.unavailable_images }) : "",
    (notificationsSearchStatus?.without_images ?? 0) > 0 ? t("core.ui.notifications.filter.visual_without_images", { count: notificationsSearchStatus?.without_images }) : "",
  ].filter(Boolean).join(" ");
  const timeFormatter = timeRange ? new Intl.DateTimeFormat(locale, {
    timeZone: timeRange.timezone, dateStyle: "short", timeStyle: "short",
  }) : null;
  const timeSearchMessage = timezoneRequired ? t("core.ui.notifications.filter.timezone_required")
    : timeRange && timeFormatter ? t("core.ui.notifications.filter.time_range", {
      start: timeFormatter.format(new Date(timeRange.created_after * 1000)),
      end: timeFormatter.format(new Date(timeRange.created_before * 1000)), timezone: timeRange.timezone,
    }) : null;
  const pathname = usePathname();
  const normalizedPathname = normalizePathname(pathname);
  const routeCameraLiveViewId = liveViewIdFromCameraLivePath(normalizedPathname);
  const [isRenderModalOpen, setIsRenderModalOpen] = useState(false);
  const [isCompositionModalOpen, setIsCompositionModalOpen] = useState(false);
  const [actionsOpen, setActionsOpen] = useState(false);
  const [isRenderViewSelectorOpen, setIsRenderViewSelectorOpen] = useState(false);
  const [isCameraLiveModalOpen, setIsCameraLiveModalOpen] = useState(false);
  const [activeElementId, setActiveElementId] = useState<string | null>(null);
  const activationRevision = useRef(0);
  const [imageModal, setImageModal] = useState<{ url: string; title: string; subtitle?: string } | null>(null);
  const [historyAssistantId, setHistoryAssistantId] = useState<string | null>(null);
  const previousHistorySelection = useRef<string | null>(null);
  const [isNotificationDetailsOpen, setIsNotificationDetailsOpen] = useState(false);
  const closeNotificationDetails = () => {
    setIsNotificationDetailsOpen(false);
    if (historyAssistantId && previousHistorySelection.current) onSelectNotification(previousHistorySelection.current);
    previousHistorySelection.current = null;
  };
  useLayoutEffect(() => {
    onNotificationDetailsOpenChange(isNotificationDetailsOpen);
    return () => onNotificationDetailsOpenChange(false);
  }, [isNotificationDetailsOpen, onNotificationDetailsOpenChange]);
  const [notificationImageIndex, setNotificationImageIndex] = useState(0);
  const [failedNotificationImageUrls, setFailedNotificationImageUrls] = useState<Set<string>>(() => new Set());
  const [fullscreenNotificationImageOpen, setFullscreenNotificationImageOpen] = useState(false);
  const [fullscreenNotificationImageIndex, setFullscreenNotificationImageIndex] = useState(0);
  const selectedNotificationRef = useRef<HTMLButtonElement | null>(null);
  const noticeTrigger = useRef<HTMLButtonElement | null>(null);
  const [notificationsExpanded, setNotificationsExpanded] = useState(false);
  const [notificationsOpen, setNotificationsOpen] = useState(() => Boolean(onReturnFromHistory) || new URLSearchParams(window.location.search).get("notices") === "1" || loadNotificationsOpen());
  const notificationsToggleRef = useRef<HTMLButtonElement | null>(null);
  const collapseButton = useRef<HTMLButtonElement>(null);
  const viewSelector = useRef<HTMLButtonElement>(null);
  const mapSelection = useRef<HTMLButtonElement>(null);
  const focusAfterToggle = useRef(false);
  useLayoutEffect(() => {
    if (!focusAfterToggle.current) return;
    focusAfterToggle.current = false;
    (notificationsOpen ? collapseButton : notificationsToggleRef).current?.focus({ preventScroll: true });
  }, [notificationsOpen]);
  const detailsWereOpen = useRef(false);
  useEffect(() => {
    if (detailsWereOpen.current && !isNotificationDetailsOpen) {
      if (!notificationsOpen) notificationsToggleRef.current?.focus({ preventScroll: true });
      else noticeTrigger.current?.focus({ preventScroll: true });
      noticeTrigger.current = null;
    }
    detailsWereOpen.current = isNotificationDetailsOpen;
  }, [isNotificationDetailsOpen, notificationsOpen]);
  const filter = notificationsFilter;
  const isFlowHistory = Boolean(onReturnFromHistory && filter.dataFilter?.["@pipeline_name"]);
  const closeHistoryLabel = isFlowHistory
    ? locale.startsWith("pt") ? "Voltar ao fluxo" : "Back to flow"
    : t("core.ui.notifications.aria_close");
  const setFilter = onNotificationsFilterChange;
  const [isFilterPopoverOpen, setIsFilterPopoverOpen] = useState(false);
  const [periodResetRevision, setPeriodResetRevision] = useState(0);
  const locations = useHistoryLocationOptions(isFilterPopoverOpen || Boolean(filter.dataFilter?.camera_id || filter.dataFilter?.area_id));
  const openNotificationSearch = () => {
    setIsFilterPopoverOpen(true);
  };
  const [historyReturnId, setHistoryReturnId] = useState<string | null>(null);
  const [historyReturnError, setHistoryReturnError] = useState(false);
  useEffect(() => {
    if (!historyRequest) return;
    setHistoryReturnId(historyRequest.returnToNotification ?? null);
    setHistoryReturnError(false);
    setFilter({ priorities: ALL_PRIORITIES, types: [], query: "", extension: historyRequest.selection });
    setNotificationsOpen(true); setIsNotificationDetailsOpen(false); setIsFilterPopoverOpen(false);
    onHistoryRequestHandled();
  }, [historyRequest]);
  const returnToHistoryOrigin = async () => {
    if (!historyReturnId) return;
    try { await onOpenHistoryNotification(historyReturnId); setIsNotificationDetailsOpen(true); setHistoryReturnId(null); }
    catch { setHistoryReturnError(true); }
  };

  const [notificationsNowMs, setNotificationsNowMs] = useState(activityNow);
  const filterButtonRef = useRef<HTMLButtonElement | null>(null);
  const [renderMode, setRenderMode] = useState<RenderMode>(() => {
    if (routeCameraLiveViewId !== null) return "camera-live";
    if (requestedMetrics && canReadPipelines) return "metrics";
    try {
      const saved = localStorage.getItem(RENDER_MODE_STORAGE_KEY);
      if (saved && isActivityMode(saved) && (onReturnFromHistory || !canReadPipelines)) return "3d";
      return saved && saved.trim() ? saved.trim() : "3d";
    } catch {
      return "3d";
    }
  });
  const activity = isActivityMode(renderMode);
  const live = isLivePeriod(filter.period);
  const [pipelineNames, setPipelineNames] = useState<string[]>(() => requestedMetrics?.pipelineName ? [requestedMetrics.pipelineName] : []);
  const flows = { names: pipelineNames, onChange: setPipelineNames };
  const captureReading = useMemo<CaptureReadingState>(() => ({}), [canReadPipelines, filter.timeRange]);
  const metricsReading = useMemo<MetricsReadingState>(() => ({}), [canReadPipelines, filter.timeRange, requestedMetrics?.revision]);
  const notificationFilter = useMemo(() => {
    if (filter.extension || filter.automaticRuleId || (filter.semantic && filter.query.trim())) return undefined;
    const { priorities, types, query, dataFilter } = filter;
    return { priorities, types, query, dataFilter };
  }, [filter]);
  const [foldAlerts, setFoldAlerts] = useState(true);
  const [openingAlert, setOpeningAlert] = useState(false);
  const notificationRequest = useRef(0);
  const openCaptureNotice = useCallback(async (id: string) => {
    const request = ++notificationRequest.current;
    setHistoryReturnError(false);
    setOpeningAlert(true);
    try {
      await onOpenHistoryNotification(id);
      if (request === notificationRequest.current) {
        setNotificationImageIndex(0);
        setIsNotificationDetailsOpen(true);
      }
    } catch (error) {
      if (!isAbortError(error) && request === notificationRequest.current) {
        setHistoryReturnError(true);
      }
    } finally {
      if (request === notificationRequest.current) setOpeningAlert(false);
    }
  }, [onOpenHistoryNotification]);
  const [periodReference, setPeriodReference] = useState<{ id: string; second: number }>();
  const changePeriod = useCallback<typeof setFilter>(next => {
    setPeriodReference(undefined);
    if (!onReturnFromHistory) {
      onClearNotification();
      setIsNotificationDetailsOpen(false);
    }
    setFilter(next);
  }, [onClearNotification, onReturnFromHistory, setFilter]);
  const applyChartPeriod = useCallback((start: number, end: number) => {
    const period = periodFromSeconds(start, end);
    const timeRange = resolveNotificationPeriod(period);
    changePeriod(previous => ({ ...previous, period, timeRange }));
  }, [changePeriod]);
  useEffect(() => {
    if (activity && !canReadPipelines) setRenderMode("3d");
  }, [activity, canReadPipelines]);
  useLayoutEffect(() => {
    activationRevision.current++;
    setActiveElementId(null);
  }, [activeCompositionId, renderMode]);
  const streamingAvailability = useContext(StreamingAvailabilityContext);
  const [cameraLiveViews, setCameraLiveViews] = useState<StreamingCameraLiveView[]>([]);
  const [cameraLiveViewsLoading, setCameraLiveViewsLoading] = useState(true);
  const [cameraLiveViewsError, setCameraLiveViewsError] = useState<string | null>(null);
  const [selectedCameraLiveViewId, setSelectedCameraLiveViewId] = useState(() => {
    if (routeCameraLiveViewId !== null) return routeCameraLiveViewId;
    return readLastCameraLiveViewId();
  });
  const [streamsOverlayVisible, setStreamsOverlayVisible] = useState(true);
  useEffect(() => {
    if (renderMode === "geographic" && notificationsExpanded) selectedNotificationRef.current?.scrollIntoView({ block: "nearest" });
  }, [activeNotificationId, notificationsExpanded, renderMode]);
  const notificationScrollRef = useRef<HTMLDivElement | null>(null);
  const noticeReading = useRef({ filter, top: 0 });
  useLayoutEffect(() => {
    const list = notificationScrollRef.current;
    if (noticeReading.current.filter !== filter) noticeReading.current = { filter, top: 0 };
    if (list) list.scrollTop = noticeReading.current.top;
  }, [filter, notificationsOpen]);
  const notificationSentinelRef = useRef<HTMLDivElement | null>(null);
  const outsideDivider = useRef<HTMLDivElement | null>(null);
  const loadOutside = outside?.load;
  const automaticOutside = Boolean(loadOutside && !outside?.started && !notificationsHasMore &&
    !notificationsLoading && !filter.extension && !(filter.semantic && filter.query.trim()));
  useEffect(() => {
    const separator = outsideDivider.current;
    if (!notificationsOpen || !automaticOutside || !separator || !loadOutside || typeof IntersectionObserver === "undefined") return;
    // Only load the first outside page once the reader reaches the divider.
    // Explicit searches backed by providers or inference require a click.
    const observer = new IntersectionObserver(entries => {
      if (!entries.at(-1)?.isIntersecting) return;
      observer.disconnect();
      void loadOutside();
    }, { root: notificationScrollRef.current, rootMargin: "80px" });
    observer.observe(separator);
    return () => observer.disconnect();
  }, [notificationsOpen, automaticOutside, loadOutside]);
  const streamsOverlayTimerRef = useRef<number | null>(null);
  const notificationPaginationUserEngagedRef = useRef(false);
  const previousRouteCameraLiveViewIdRef = useRef<string | null>(routeCameraLiveViewId);

  const clearStreamsOverlayTimer = useCallback(() => {
    const timerId = streamsOverlayTimerRef.current;
    if (timerId == null) return;
    window.clearTimeout(timerId);
    streamsOverlayTimerRef.current = null;
  }, []);

  const autoHideStreamsOverlay = !notificationsOpen && live && isLiveCameraRenderMode(renderMode) && streamingAvailability !== "loading" && streamingAvailability !== "unavailable";

  const scheduleStreamsOverlayHide = useCallback(() => {
    clearStreamsOverlayTimer();
    if (!autoHideStreamsOverlay) {
      setStreamsOverlayVisible(true);
      return;
    }
    if (document.visibilityState !== "visible") {
      setStreamsOverlayVisible(false);
      return;
    }
    streamsOverlayTimerRef.current = window.setTimeout(() => {
      streamsOverlayTimerRef.current = null;
      if (document.activeElement?.closest(".streamsHud, .streamsTileOverlay, .streamsOverlayAutoHide")) return;
      setStreamsOverlayVisible(false);
    }, STREAMS_OVERLAY_IDLE_MS);
  }, [clearStreamsOverlayTimer, autoHideStreamsOverlay]);

  const hasOpenRealtimeNotifications = useMemo(
    () => notifications.some(notificationIsOpenRealtime) || notificationIsOpenRealtime(activeNotificationRaw),
    [activeNotificationRaw, notifications],
  );

  useEffect(() => {
    if (!hasOpenRealtimeNotifications) return;
    setNotificationsNowMs(activityNow());
    const handle = window.setInterval(() => {
      setNotificationsNowMs(activityNow());
    }, 1000);
    return () => {
      window.clearInterval(handle);
    };
  }, [hasOpenRealtimeNotifications]);

  const displayNotifications = useMemo(
    () => notifications.map((notification) => withLiveDuration(notification, notificationsNowMs)),
    [notifications, notificationsNowMs],
  );

  useEffect(() => {
    if (!autoHideStreamsOverlay) {
      clearStreamsOverlayTimer();
      setStreamsOverlayVisible(true);
      return;
    }

    const showOverlays = () => {
      setStreamsOverlayVisible(true);
      scheduleStreamsOverlayHide();
    };

    const onMouseMove = () => showOverlays();
    const onKeyDown = () => showOverlays();
    const onVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        showOverlays();
        return;
      }
      clearStreamsOverlayTimer();
      setStreamsOverlayVisible(false);
    };

    showOverlays();
    window.addEventListener("mousemove", onMouseMove);
    window.addEventListener("pointerdown", showOverlays);
    window.addEventListener("focusin", showOverlays);
    window.addEventListener("keydown", onKeyDown);
    document.addEventListener("visibilitychange", onVisibilityChange);

    return () => {
      window.removeEventListener("mousemove", onMouseMove);
      window.removeEventListener("pointerdown", showOverlays);
      window.removeEventListener("focusin", showOverlays);
      window.removeEventListener("keydown", onKeyDown);
      document.removeEventListener("visibilitychange", onVisibilityChange);
      clearStreamsOverlayTimer();
    };
  }, [clearStreamsOverlayTimer, autoHideStreamsOverlay, scheduleStreamsOverlayHide]);

  const activeNotification = useMemo(
    () => (activeNotificationRaw ? withLiveDuration(activeNotificationRaw, notificationsNowMs) : null),
    [activeNotificationRaw, notificationsNowMs],
  );

  const selectedThumbnail = activeNotification ? previewUrl(notificationThumbnailUrl(activeNotification) ?? "") : null;
  const firstFlowNoticeReviewed = useRef(false);
  useEffect(() => {
    if (!isFlowHistory || firstFlowNoticeReviewed.current || notificationsLoading || notificationsError) return;
    if (!notifications.length) {
      firstFlowNoticeReviewed.current = true;
      return;
    }
    if (!activeNotification || activeNotification.id !== notifications[0].id) return;
    firstFlowNoticeReviewed.current = true;
    setIsNotificationDetailsOpen(true);
  }, [isFlowHistory, notificationsLoading, notificationsError, notifications, activeNotification]);
  const activeNotificationImages = useMemo(() => {
    if (!activeNotification) return [];
    return notificationImageItems(activeNotification).filter((item) => !failedNotificationImageUrls.has(item.url.trim()));
  }, [activeNotification, failedNotificationImageUrls]);

  const activeNotificationImage = activeNotificationImages[notificationImageIndex] ?? null;

  const activeNotificationDetails = useMemo(() => {
    if (!activeNotification) return [] as NotificationDetailField[];
    const payload = asRecord(activeNotification.payload);
    const data = asRecord(payload.data);
    const event = asRecord(payload.event);

    const out: NotificationDetailField[] = [];
    const push = (label: string, valueRaw: unknown, technical = false) => {
      const value = asTrimmedString(valueRaw);
      if (!value) return;
      out.push({ label, value, technical });
    };

    const cameraName = asTrimmedString(data.camera_name);
    const cameraId = asTrimmedString(data.camera_id);
    const subject = asRecord(payload.subject) || asRecord(data.subject);
    const subjectId = asTrimmedString(payload.subject_id) || asTrimmedString(subject?.id);
    const subjectType = asTrimmedString(payload.subject_type) || asTrimmedString(subject?.type);
    const trackingId = asTrimmedString(payload.tracking_id) || asTrimmedString(data.tracking_id);
    const eventId = asTrimmedString(payload.event_id) || asTrimmedString(data.event_id);
    const eventCode = asTrimmedString(payload.event_code) || asTrimmedString(data.event_code);
    const duration = event.duration_status === "interrupted" ? t("activity.duration_interrupted")
      : payload.source === "pipelines" && event.duration_seconds === 0
      ? t("core.ui.notifications.details.single_observation")
      : formatDurationVerbose(event.duration_seconds, locale);
    const createdAt = formatDateTimeLong(locale, activeNotification.createdAt);
    const updatedAt = formatDateTimeLong(locale, activeNotification.updatedAt);

    push(t("core.ui.notifications.details.meta.type", {}, "Type"), activeNotification.type, true);
    push(t("core.ui.notifications.details.meta.priority", {}, "Priority"), t(`core.ui.notifications.filter.priority.${notificationPriority(activeNotification)}`, {}, notificationPriority(activeNotification)));
    push(t("core.ui.notifications.details.meta.status", {}, "Status"), asTrimmedString(payload.status) ? t(`core.ui.notifications.details.status.${payload.status}`, {}, asTrimmedString(payload.status)) : "");
    push(t("core.ui.notifications.details.meta.lifecycle", {}, "Lifecycle"), payload.lifecycle, true);
    push(t("core.ui.notifications.details.meta.pipeline", {}, "Pipeline"), payload.pipeline_name, true);
    push(t("core.ui.notifications.details.meta.camera", {}, "Camera"), cameraName);
    if (!cameraName) push(t("core.ui.notifications.details.meta.camera", {}, "Camera"), cameraId, true);
    push(t("core.ui.notifications.details.meta.area", {}, "Area"), data.area_label);
    push(t("core.ui.notifications.details.meta.subject_id"), subjectId, true);
    push(t("core.ui.notifications.details.meta.subject_type"), subjectType, true);
    push(t("core.ui.notifications.details.meta.event_id", {}, "Event ID"), eventId, true);
    push(t("core.ui.notifications.details.meta.event_code", {}, "Event code"), eventCode, true);
    push(t("core.ui.notifications.details.meta.tracking_id", {}, "Tracking ID"), trackingId, true);
    push(payload.source === "pipelines"
      ? t("core.ui.notifications.details.meta.observed_duration", {}, "Duration through last update")
      : t("core.ui.notifications.details.meta.duration", {}, "Duration"), duration);
    if (event.duration_status === "clock_changed") {
      push(t("core.ui.notifications.details.meta.duration", {}, "Duration"),
        t("core.ui.notifications.details.meta.clock_changed", {}, "Time reference changed; duration unavailable"));
    }
    if (event.duration_status === "invalid_interval") {
      push(t("core.ui.notifications.details.meta.duration", {}, "Duration"),
        t("core.ui.notifications.details.meta.invalid_interval", {}, "Invalid time interval; duration unavailable"));
    }
    push(t("core.ui.notifications.details.meta.created_at", {}, "Created"), createdAt);
    push(t("core.ui.notifications.details.meta.updated_at", {}, "Updated"), updatedAt);

    out.push({
      label: t("core.ui.notifications.details.meta.images", {}, "Images"),
      value: String(activeNotificationImages.length),
      technical: activeNotificationImages.length === 0,
    });
    return out;
  }, [activeNotification, activeNotificationImages.length, locale, t]);

  const activeNotificationSubtitle = useMemo(() => {
    if (!activeNotification) return null;
    const payload = asRecord(activeNotification.payload);
    const data = asRecord(payload.data);
    const camera = asTrimmedString(data.camera_name);
    const area = asTrimmedString(data.area_label);
    const parts = [camera, area].filter(Boolean);
    if (!parts.length) return null;
    return parts.join(" • ");
  }, [activeNotification]);

  const formatNotificationImageMeta = useCallback((item: NotificationImageItem): string | null => {
    const parts: string[] = [
      t(`core.ui.notifications.details.image_source.${item.source}`, {}, item.source),
    ];
    if (typeof item.confidence === "number") {
      parts.push(`${Math.round(item.confidence * 100)}%`);
    }
    const tsLabel = formatTimestampMillis(locale, item.publishedAtMs);
    if (tsLabel) parts.push(t("core.ui.notifications.details.image_published", { time: tsLabel }, `Published: ${tsLabel}`));
    return parts.join(" • ");
  }, [locale, t]);

  const activeNotificationImageMeta = useMemo(() => {
    if (!activeNotificationImage) return null;
    return formatNotificationImageMeta(activeNotificationImage);
  }, [activeNotificationImage, formatNotificationImageMeta]);

  const fullscreenNotificationImageItems = useMemo<FullscreenImageViewerItem[]>(
    () =>
      activeNotificationImages.map((item) => ({
        id: item.id,
        url: item.url,
        label: item.label,
        meta: formatNotificationImageMeta(item) ?? undefined,
      })),
    [activeNotificationImages, formatNotificationImageMeta],
  );

  const openFullscreenNotificationImage = useCallback((index: number) => {
    requestFullscreenImageViewer();
    setFullscreenNotificationImageIndex(index);
    setFullscreenNotificationImageOpen(true);
  }, []);

  const markNotificationImageFailed = useCallback((url: string) => {
    const key = url.trim();
    if (!key) return;
    setFailedNotificationImageUrls((prev) => {
      if (prev.has(key)) return prev;
      const next = new Set(prev);
      next.add(key);
      return next;
    });
  }, []);

  const showPrevNotificationImage = useCallback(() => {
    setNotificationImageIndex((prev) => {
      const total = activeNotificationImages.length;
      if (total <= 1) return 0;
      return (prev - 1 + total) % total;
    });
  }, [activeNotificationImages.length]);

  const showNextNotificationImage = useCallback(() => {
    setNotificationImageIndex((prev) => {
      const total = activeNotificationImages.length;
      if (total <= 1) return 0;
      return (prev + 1) % total;
    });
  }, [activeNotificationImages.length]);

  const activeNotificationRenderer = useMemo(() => {
    if (!activeNotification) return null;
    return notificationRenderers.find((r) => r.type === activeNotification.type) ?? null;
  }, [activeNotification, notificationRenderers]);

  const activeNotificationExtensionDetails = activeNotification
    ? notificationDetailPanels.filter(panel => panel.supports(activeNotification)).map(panel => (
      <React.Fragment key={panel.id}>{panel.render(activeNotification)}</React.Fragment>
    )) : null;

  const activeElement = useMemo(
    () => (activeElementId ? elements.find((e) => e.id === activeElementId) ?? null : null),
    [activeElementId, elements],
  );
  const activeType = activeElement ? elementTypesById[activeElement.type] ?? null : null;

  const actionTitle = activeElement ? activeElement.name : t("core.ui.action");
  const isActionModalOpen = Boolean(activeElement);
  const enabledCameraLiveViews = useMemo(() => enabledLiveViewItems(cameraLiveViews), [cameraLiveViews]);
  const selectedCameraLiveView = useMemo(
    () =>
      selectedCameraLiveViewId
        ? enabledCameraLiveViews.find((item) => String(item.id || "").trim() === selectedCameraLiveViewId) ?? null
        : null,
    [enabledCameraLiveViews, selectedCameraLiveViewId],
  );
  const cameraLiveButtonLabel =
    liveViewDisplayName(selectedCameraLiveView, selectedCameraLiveViewId) ||
    (cameraLiveViewsLoading
      ? t("core.ui.loading", {}, "Loading...")
      : t("core.ui.camera_live.select", {}, "Select camera"));
  const selectCameraLiveView = useCallback((liveViewId: string, options: { remember?: boolean } = {}) => {
    const normalizedLiveViewId = String(liveViewId || "").trim();
    setSelectedCameraLiveViewId(normalizedLiveViewId);
    setRenderMode("camera-live");
    if (normalizedLiveViewId) {
      if (options.remember !== false) writeLastCameraLiveViewId(normalizedLiveViewId);
      navigate(buildCameraLivePath(normalizedLiveViewId));
    } else {
      navigate(CAMERA_LIVE_BASE_PATH);
    }
  }, []);

  const rememberRenderMode = useCallback((mode: RenderMode, explicit = false) => {
    if (onReturnFromHistory) return;
    try {
      // Temporary lack of permission must not erase an activity preference.
      if (!explicit && !canReadPipelines && (isActivityMode(mode) ||
          (mode === "3d" && isActivityMode(localStorage.getItem(RENDER_MODE_STORAGE_KEY) ?? "")))) return;
      localStorage.setItem(RENDER_MODE_STORAGE_KEY, mode);
    } catch { /* Storage is optional inside a web view. */ }
  }, [canReadPipelines, onReturnFromHistory]);
  useEffect(() => { rememberRenderMode(renderMode); }, [renderMode, rememberRenderMode]);
  const chooseRenderMode = (mode: RenderMode) => {
    if (mode === renderMode) rememberRenderMode(mode, true);
    setRenderMode(mode);
    setIsRenderModalOpen(false);
  };

  useEffect(() => {
    if (streamingAvailability === "loading" || streamingAvailability === "unavailable") {
      setCameraLiveViews([]);
      setCameraLiveViewsError(null);
      setCameraLiveViewsLoading(streamingAvailability === "loading");
      return;
    }
    let cancelled = false;
    let requestController: AbortController | null = null;

    const loadCameraLiveViews = async (showLoading: boolean) => {
      if (document.hidden) return;
      if (showLoading) setCameraLiveViewsLoading(true);
      requestController?.abort();
      const controller = new AbortController();
      requestController = controller;
      try {
        const payload = await listStreamingCameraLiveViews({ signal: controller.signal });
        if (cancelled || controller.signal.aborted) return;
        setCameraLiveViews(Array.isArray(payload) ? payload : []);
        setCameraLiveViewsError(null);
      } catch (error) {
        if (cancelled || controller.signal.aborted || isAbortError(error)) return;
        setCameraLiveViewsError(errorMessage(error));
      } finally {
        if (!cancelled && !controller.signal.aborted) setCameraLiveViewsLoading(false);
        if (requestController === controller) requestController = null;
      }
    };

    void loadCameraLiveViews(true);
    const intervalId = window.setInterval(() => {
      void loadCameraLiveViews(false);
    }, LIVE_VIEWS_REFRESH_MS);
    const onVisibilityChange = () => {
      if (document.hidden) requestController?.abort();
      else void loadCameraLiveViews(false);
    };
    document.addEventListener("visibilitychange", onVisibilityChange);

    return () => {
      cancelled = true;
      requestController?.abort();
      window.clearInterval(intervalId);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [streamingAvailability]);

  useEffect(() => {
    const previousRouteCameraLiveViewId = previousRouteCameraLiveViewIdRef.current;
    previousRouteCameraLiveViewIdRef.current = routeCameraLiveViewId;
    if (routeCameraLiveViewId === null) return;
    if (renderMode !== "camera-live") {
      if (previousRouteCameraLiveViewId !== routeCameraLiveViewId) {
        setRenderMode("camera-live");
        setSelectedCameraLiveViewId(routeCameraLiveViewId);
      }
      return;
    }
    if (selectedCameraLiveViewId !== routeCameraLiveViewId) {
      setSelectedCameraLiveViewId(routeCameraLiveViewId);
    }
  }, [renderMode, routeCameraLiveViewId, selectedCameraLiveViewId]);

  useEffect(() => {
    if (renderMode === "camera-live" || routeCameraLiveViewId === null) return;
    replace("/");
  }, [renderMode, routeCameraLiveViewId]);

  useEffect(() => {
    if (onReturnFromHistory || renderMode !== "camera-live" || routeCameraLiveViewId !== null || cameraLiveViewsLoading) return;
    const rememberedLiveViewId = readLastCameraLiveViewId();
    const rememberedEnabled = rememberedLiveViewId
      ? enabledCameraLiveViews.find((item) => String(item.id || "").trim() === rememberedLiveViewId)
      : null;
    const selectedEnabled = selectedCameraLiveViewId
      ? enabledCameraLiveViews.find((item) => String(item.id || "").trim() === selectedCameraLiveViewId)
      : null;
    const nextLiveViewId =
      String(rememberedEnabled?.id || selectedEnabled?.id || enabledCameraLiveViews[0]?.id || rememberedLiveViewId || selectedCameraLiveViewId || "").trim();
    if (!nextLiveViewId) return;
    if (selectedCameraLiveViewId !== nextLiveViewId) setSelectedCameraLiveViewId(nextLiveViewId);
    replace(buildCameraLivePath(nextLiveViewId));
  }, [cameraLiveViewsLoading, enabledCameraLiveViews, onReturnFromHistory, renderMode, routeCameraLiveViewId, selectedCameraLiveViewId]);

  useEffect(() => {
    if (onReturnFromHistory) return;
    try {
      localStorage.setItem(NOTIFICATIONS_OPEN_STORAGE_KEY, notificationsOpen ? "1" : "0");
    } catch {
      // ignore
    }
  }, [notificationsOpen, onReturnFromHistory]);

  useEffect(() => {
    notificationPaginationUserEngagedRef.current = false;
  }, [filter]);

  useEffect(() => {
    if (activeNotificationId) return;
    setIsNotificationDetailsOpen(false);
    setNotificationImageIndex(0);
    setFullscreenNotificationImageOpen(false);
    setFullscreenNotificationImageIndex(0);
  }, [activeNotificationId]);

  useEffect(() => {
    setNotificationImageIndex(0);
    setFullscreenNotificationImageOpen(false);
    setFullscreenNotificationImageIndex(0);
  }, [activeNotificationId]);

  useEffect(() => {
    if (notificationImageIndex < activeNotificationImages.length) return;
    setNotificationImageIndex(0);
  }, [activeNotificationImages.length, notificationImageIndex]);

  useEffect(() => {
    if (!isNotificationDetailsOpen) return;
    function onKeyDown(event: KeyboardEvent): void {
      const target = event.target;
      if (event.defaultPrevented || (target instanceof HTMLElement && (
        target.isContentEditable || target.closest('input, textarea, select, [role="textbox"], [role="combobox"], [role="listbox"], [role="slider"], [role="spinbutton"]')
      ))) return;
      if (event.key === "ArrowLeft") {
        event.preventDefault();
        showPrevNotificationImage();
      } else if (event.key === "ArrowRight") {
        event.preventDefault();
        showNextNotificationImage();
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [isNotificationDetailsOpen, showNextNotificationImage, showPrevNotificationImage]);

  useEffect(() => {
    const root = notificationScrollRef.current;
    const sentinel = notificationSentinelRef.current;
    if (!root || !sentinel) return;

    const obs = new IntersectionObserver(
      (entries) => {
        const entry = entries[0];
        if (!entry?.isIntersecting) return;
        if (!notificationPaginationUserEngagedRef.current) return;
        onLoadMoreNotifications();
      },
      { root, rootMargin: "220px" },
    );

    obs.observe(sentinel);
    return () => obs.disconnect();
  }, [onLoadMoreNotifications, notificationsOpen]);

  const handleElementActivated = (elementId: string, intent?: "click" | "dblclick" | "longpress") => {
    const el = elements.find((e) => e.id === elementId) ?? null;
    const def = el ? elementTypesById[el.type] ?? null : null;

    if (!el || !def) return;

    const revision = ++activationRevision.current;
    if (intent === "click" && def.primaryAction) {
      // A late failure belongs to this element, even if another detail is now open.
      const showDetails = () => {
        if (revision === activationRevision.current) setActiveElementId(elementId);
      };
      Promise.resolve(def.primaryAction({ element: el, api, update: (patch) => updateElement(el.id, patch) }))
        .then((handled) => {
          if (!handled) showDetails();
        })
        .catch((err) => {
          console.error(`[primaryAction:${el.type}]`, err);
          showDetails();
        });
      return;
    }

    setActiveElementId(elementId);
  };

  const availableTypes = useMemo(() => {
    const seen = new Set<string>();
    for (const n of displayNotifications) {
      if (typeof n.type === "string" && n.type) seen.add(n.type);
    }
    return Array.from(seen).sort();
  }, [displayNotifications]);

  const origins = useMemo(() => {
    if (!activeNotificationId) return undefined;
    return activeNotificationRaw ? notificationSources(activeNotificationRaw) : new Map<string, Set<string>>();
  }, [activeNotificationId, activeNotificationRaw]);
  // Keep players mounted on duration updates and on events from the same sources.
  const sourceKey = origins && JSON.stringify(Array.from(origins, ([camera, sources]) => [camera, [...sources]]));
  const notificationCameraSources = useMemo(() => origins, [sourceKey]);
  const mapNotifications = useMemo(() => activeNotification ? [activeNotification] : notifications, [activeNotification, notifications]);
  const visibleNotifications = displayNotifications;
  const lines = useMemo(() => notificationLines(displayNotifications), [displayNotifications]);
  const otherLines = useMemo(() => notificationLines(outside?.items ?? []), [outside?.items]);
  const hasRepetitions = lines.length < displayNotifications.length || otherLines.length < (outside?.items.length ?? 0);
  const countIsPartial = notificationsCount.through_seq == null && (notificationsHasMore || filter.extension || (filter.semantic && filter.query.trim()));
  const badgeLabel = notificationsCount.total > 999 ? "999+" : String(notificationsCount.total) + (countIsPartial && notificationsHasMore ? "+" : "");
  const noticeSummary = countIsPartial
    ? t("core.ui.notifications.loadedCount", { total: notificationsCount.total })
    : t("core.ui.notifications.unreadCount", {
        total: notificationsCount.total, unread: notificationsCount.unread_total,
      });
  const selectedSecond = Date.parse(activeNotification?.createdAt ?? activeNotification?.updatedAt ?? "") / 1000;
  const previewSpace = activeNotification && activeNotificationRenderer?.create2DOverlay && compositions.length > 1 && (
    <NotificationSpacePreview key={activeNotification.id} spaces={compositions} activeSpace={activeCompositionId}
      renderer={activeNotificationRenderer} notification={activeNotification} elementTypesById={elementTypesById} />
  );
  const outsidePeriod = activeNotificationOutsidePeriod && (
    <div className="periodFocus">
      <strong role="status">{t("core.ui.notifications.period.expired")}</strong>
      {Number.isFinite(selectedSecond) && <button className="chipButton" type="button" onClick={() => {
        applyChartPeriod(Math.max(0, selectedSecond - 150), selectedSecond + 150);
        if (activeNotificationId) setPeriodReference({ id: activeNotificationId, second: selectedSecond });
        closeNotificationDetails();
      }}>{t("core.ui.notifications.period.center")}</button>}
    </div>
  );
  const clearSelection = () => {
    closeNotificationDetails();
    onClearNotification();
  };

  const filterRestrictive = useMemo(() => isFilterRestrictive(filter), [filter]);

  const togglePriorityFilter = useCallback((prio: Priority) => {
    setFilter((prev) => {
      const has = prev.priorities.includes(prio);
      const next = has ? prev.priorities.filter((p) => p !== prio) : [...prev.priorities, prio];
      return next.length ? { ...prev, priorities: next } : prev;
    });
  }, []);

  const toggleTypeFilter = useCallback((type: string) => {
    setFilter((prev) => {
      const has = prev.types.includes(type);
      const next = has ? prev.types.filter((t) => t !== type) : [...prev.types, type];
      return { ...prev, types: next };
    });
  }, []);

  const clearFilter = useCallback(() => {
    changePeriod(initialFilter());
    setPeriodResetRevision(previous => previous + 1);
  }, [changePeriod]);
  const noteNotificationPaginationUserEngagement = useCallback(() => {
    notificationPaginationUserEngagedRef.current = true;
  }, []);

  const orderedRenderViews = useMemo(
    () =>
      [...renderViews]
        .filter((view) => view.id && !isBuiltinRenderMode(view.id))
        .sort((a, b) => (a.order ?? 1000) - (b.order ?? 1000) || a.id.localeCompare(b.id)),
    [renderViews],
  );
  const activeRenderView = orderedRenderViews.find((view) => view.id === renderMode) ?? null;
  // The floor plans and 3D include the notification in their full-scene fit.
  // The map and extensions also need to distinguish user choices from feed updates.
  const autoFrameNotification = !initialViewBounds || hasRequestedFrame;

  useEffect(() => {
    setIsRenderViewSelectorOpen(false);
  }, [renderMode, onReturnFromHistory]);

  useEffect(() => {
    if (isBuiltinRenderMode(renderMode) || activeRenderView || !allExtensionsLoaded) return;
    setRenderMode("3d");
  }, [activeRenderView, allExtensionsLoaded, renderMode]);

  const renderViewText = useCallback(
    (value: RenderViewDefinition["name"] | RenderViewDefinition["description"] | undefined, fallback: string) => {
      if (!value) return fallback;
      if (typeof value === "string") return value;
      return t(value.key, value.params, value.fallback ?? fallback);
    },
    [t],
  );

  const renderModeLabel =
    activity ? t(`core.ui.render_modal.option_${renderMode}.title`) : renderMode === "geographic" ? t("core.map.map") : renderMode === "3d"
      ? t("core.ui.render_modal.option_3d.title", {}, "3D")
      : renderMode === "2d"
        ? t("core.ui.render_modal.option_2d.title", {}, "2D (Image)")
        : renderMode === "vector2d"
          ? t("core.ui.render_modal.option_vector2d.title", {}, "2D (Plan)")
          : renderMode === "streams"
            ? t("core.ui.render_modal.option_streams.title", {}, "Camera Grid")
            : renderMode === "camera-live"
              ? t("core.ui.render_modal.option_camera_live.title", {}, "Live Camera")
              : activeRenderView
                ? renderViewText(activeRenderView.name, activeRenderView.id)
                : t("core.ui.render_modal.option_loading.title");
  const renderButtonLabel = renderModeLabel || t("core.ui.rendering");
  const compositionButtonLabel = compositionName.trim() || t("core.ui.composition");
  const viewportLoadingMessage =
    isLiveCameraRenderMode(renderMode) || activity
      ? null
      : !compositionLoaded
        ? t("core.ui.viewport_loading.composition", {}, "Loading composition...")
        : !criticalExtensionsLoaded
          ? t("core.ui.viewport_loading.extensions", {}, "Loading extensions...")
          : !isBuiltinRenderMode(renderMode) && !activeRenderView && !allExtensionsLoaded
            ? t("core.ui.viewport_loading.extensions", {}, "Loading extensions...")
          : null;

  useEffect(() => {
    if (viewportLoadingMessage) return;
    onViewportReady();
  }, [onViewportReady, viewportLoadingMessage]);

  const renderNotice = (n: ReadableNotification, outside = false) => {
    const select = () => {
      onSelectNotification(n.id, outside ? n : undefined);
    };
    const renderer = notificationRenderers.find((r) => r.type === n.type);
    const time = formatDateTimeShort(locale, n.createdAt ?? n.updatedAt, true);
    const title = notificationTitle(n);
    const priority = notificationPriority(n);
    const priorityClass =
      priority === "high" ? "isHigh" : priority === "low" ? "isLow" : "isMedium";
    const isActive = Boolean(activeNotificationId && n.id === activeNotificationId);
    const rawThumbUrl = previewUrl(notificationThumbnailUrl(n) ?? "");
    const thumbUrl = rawThumbUrl && !failedNotificationImageUrls.has(rawThumbUrl.trim()) ? rawThumbUrl : null;
    const card = (
      <button
        className={["card", "cardButton", "notificationCard", isActive ? "isActive" : ""].filter(Boolean).join(" ")}
        type="button"
        key={n.id}
        ref={isActive ? selectedNotificationRef : undefined}
        aria-pressed={isActive}
        data-reference={n.id === periodReference?.id || undefined}
        onClick={event => {
          noticeTrigger.current = event.currentTarget;
          select();
          if (renderMode === "geographic") {
            setNotificationsExpanded(false);
            if (event.detail === 0) requestAnimationFrame(() => mapSelection.current?.focus({ preventScroll: true }));
          }
          else if (shouldAutoCloseNotificationsAfterSelect()) {
            if (!onReturnFromHistory) setNotificationsOpen(false);
            setNotificationImageIndex(0);
            setIsNotificationDetailsOpen(true);
          }
        }}
        onDoubleClick={event => {
          noticeTrigger.current = event.currentTarget;
          select();
          setNotificationImageIndex(0);
          setIsNotificationDetailsOpen(true);
        }}
      >
        <div className="notificationCardGrid">
          <div className="notificationCardMain">
            <div className="notificationCardHeader">
              <div className="notificationCardTitleRow">
                <span className={["notificationPriorityDot", priorityClass].join(" ")} aria-hidden="true" />
                <div className="notificationCardTitle">
                  {n.id === periodReference?.id && <span className="noticeReference">{t("core.ui.notifications.reference")} · </span>}
                  {title}
                </div>
                {n.viewed === false && <span className="alertUnread" role="img" aria-label={t("core.ui.notifications.unread")} />}
              </div>
              {time ? <div className="notificationCardTime">{time}</div> : null}
            </div>

            <div className="notificationCardBody">
              {notificationDetailPanels.filter((panel) => panel.supports(n)).map((panel) => (
                <React.Fragment key={panel.id}>{panel.renderSummary?.(n)}</React.Fragment>
              ))}
              {notificationDetailPanels.some(panel => panel.replacesRendererSummary && panel.supports(n)) ? renderNotificationSpatialStatus(n, "list") : renderer ? (
                <div className="notificationCardRenderer">{renderer.render(n)}</div>
              ) : n.description ? (
                <div className="notificationCardDesc">{n.description}</div>
              ) : null}
              {rawThumbUrl && !thumbUrl ? (
                <div className="cardBody">{t("core.ui.notifications.image_unavailable")}</div>
              ) : null}
            </div>
          </div>

          {thumbUrl ? (
            <PreviewImage observe className="notificationCardThumb" url={thumbUrl} onFailed={markNotificationImageFailed} />
          ) : null}
        </div>
      </button>
    );
    if (n.type !== "occurrences.activity") return card;
    return <div className="notificationWithNotice" key={n.id}>
      {card}
      <button className="chipButton" type="button" onClick={event => {
        noticeTrigger.current = event.currentTarget;
        select();
        if (shouldAutoCloseNotificationsAfterSelect()) setNotificationsOpen(false);
        setNotificationsExpanded(false);
        setNotificationImageIndex(0);
        setIsNotificationDetailsOpen(true);
      }}>{t("activity.openNotice")}</button>
    </div>;
  };

  const renderLines = (items: ReadableNotification[], grouped: ReturnType<typeof notificationLines>, other = false) => {
    if (!foldAlerts) return items.map(item => renderNotice(item, other));
    return grouped.map(line => {
      const first = line.items[0];
      if (line.items.length === 1) return renderNotice(first, other);
      const thumbnail = previewUrl(notificationThumbnailUrl(first) ?? "");
      return <details className="repeatedAlerts" key={line.key} open={line.items.some(item => item.id === activeNotificationId) || undefined}>
        <summary>
          {thumbnail && !failedNotificationImageUrls.has(thumbnail.trim()) && <PreviewImage observe url={thumbnail} onFailed={markNotificationImageFailed} />}
          <span><strong>{notificationTitle(first)}</strong>
            <small>{line.camera} · {t("core.ui.notifications.repeated", { count: line.items.length })}</small>
            <time>{formatDateTimeShort(locale, first.createdAt)}</time>
          </span>
          <Icon name="chevron-down" />
        </summary>
        {line.items.map(item => renderNotice(item, other))}
      </details>;
    });
  };

  const showCompositionHint = !activity && !onReturnFromHistory && !isLiveCameraRenderMode(renderMode) && renderMode !== "geographic"
    && !viewportLoadingMessage && activeRenderView?.requiresCompositionElements !== false;

  const sceneActions = !activity && !isLiveCameraRenderMode(renderMode);
  const addCamera = sceneActions && !onReturnFromHistory && (elements.length > 0 || (!viewportLoadingMessage && !showCompositionHint))
    ? onAddCamera : undefined;
  const combineActions = sceneActions && Boolean(addCamera || canEditComposition);
  const actionsLabel = t("core.ui.settings.aria") + " · " + t("core.ui.notifications.moreActions");
  return (
    <SpatialActivityProvider flows={flows} enabled={canReadPipelines && !onReturnFromHistory && ["2d","vector2d","geographic","3d"].includes(renderMode)}
      compositionId={activeCompositionId} elements={elements} elementTypesById={elementTypesById}
      activeNotificationHasSequence={activeNotification?.type === "occurrences.activity"}
      notificationFilter={notificationFilter} geographic={renderMode === "geographic"} activeNotificationId={activeNotificationId} live={live} timeRange={filter.timeRange} onOpenNotification={openCaptureNotice}>
    <div className={`screenRoot${activity ? " activityScreen" : ""}${renderMode === "geographic" ? " geographicScreen" : ""}${notificationsExpanded ? " notificationsExpanded" : ""}`}>
      <div className="viewShortcuts">
        <button className="chipButton" type="button" onClick={() => viewSelector.current?.focus()}>
          {t("core.ui.skipToControls")}
        </button>
        <button className="chipButton" type="button"
          onClick={() => (notificationsOpen ? collapseButton : notificationsToggleRef).current?.focus()}>
          {t("core.ui.skipToNotifications")}
        </button>
      </div>
      {viewportLoadingMessage ? (
        <div className={`registeredRenderView notificationSpatialViewport${notificationsOpen ? " withNotifications" : ""}`}>
          <div className="viewportRoot mainViewportLoadingRoot" role="status">
            <div className="mainViewportLoadingCard">
              <div className="mainViewportLoadingSpinner" aria-hidden="true" />
              <div className="mainViewportLoadingText">{viewportLoadingMessage}</div>
            </div>
          </div>
        </div>
      ) : canReadPipelines && isActivityMode(renderMode) ? (
        <div className={`registeredRenderView activityViewport${notificationsOpen ? " withNotifications" : ""}`}>
          {renderMode === "metrics" ? (
            <ActivityMetrics readingState={metricsReading} timeRange={filter.timeRange} live={live} onApplyRange={applyChartPeriod}
              flows={flows} onOpenNotification={openCaptureNotice} activeNotificationId={activeNotificationId} />
          ) : (
            <CaptureBrowser flows={flows} notificationFilter={notificationFilter} activeNotificationHasSequence={activeNotification?.type === "occurrences.activity"}
              readingState={captureReading} mode={renderMode} timeRange={filter.timeRange} live={live}
              activeNotificationId={activeNotificationId} onOpenNotification={openCaptureNotice} />
          )}
        </div>
      ) : renderMode === "3d" ? (
        <div className={`registeredRenderView notificationSpatialViewport${notificationsOpen ? " withNotifications" : ""}`}>
        <Viewport3D
          elements={elements}
          elementTypesById={elementTypesById}
          onElementActivated={handleElementActivated}
          viewSettings={viewSettings}
          compositionId={activeCompositionId}
          initialViewBounds={initialViewBounds}
          autoFrameNotification={autoFrameNotification}
          activeNotification={activeNotification}
          activeNotificationRenderer={activeNotificationRenderer}
          onOpenImage={(args) => {
            setImageModal({
              url: args.url,
              title: args.title ?? t("core.ui.image_preview"),
              subtitle: args.subtitle,
            });
          }}
        />
        </div>
      ) : (
        <>
          {renderMode === "geographic" ? (
            <div className={`registeredRenderView notificationSpatialViewport${notificationsOpen ? " withNotifications" : ""}`}>
            <MainGeographicViewport viewState={geographicView} compositionId={activeCompositionId} compositionName={compositionName} georeference={georeference}
              elements={elements} elementTypesById={elementTypesById} notifications={mapNotifications}
              initialViewBounds={initialViewBounds} framingNotificationId={hasRequestedFrame ? activeNotificationId : null}
              notificationRenderers={notificationRenderers} activeNotificationId={activeNotificationId}
              onActivateComposition={onActivateComposition} onElementActivated={handleElementActivated}
              onNotification={id => { onSelectNotification(id); setNotificationsOpen(true); setNotificationsExpanded(false); }}
              onImage={args => setImageModal({ ...args, title: args.title ?? t("core.ui.image_preview") })} />
            </div>
          ) : renderMode === "2d" ? (
            <div className={`registeredRenderView notificationSpatialViewport${notificationsOpen ? " withNotifications" : ""}`}>
            <MainViewport2D
              elements={elements}
              elementTypesById={elementTypesById}
              compositionId={activeCompositionId}
              initialViewBounds={initialViewBounds}
              autoFrameNotification={autoFrameNotification}
              onElementActivated={handleElementActivated}
              activeNotification={activeNotification}
              activeNotificationRenderer={activeNotificationRenderer}
            />
            </div>
          ) : renderMode === "vector2d" ? (
            <div className={`registeredRenderView notificationSpatialViewport${notificationsOpen ? " withNotifications" : ""}`}>
            <MainViewportVector2D
              elements={elements}
              elementTypesById={elementTypesById}
              compositionId={activeCompositionId}
              initialViewBounds={initialViewBounds}
              autoFrameNotification={autoFrameNotification}
              onElementActivated={handleElementActivated}
              activeNotification={activeNotification}
              activeNotificationRenderer={activeNotificationRenderer}
            />
            </div>
          ) : activeRenderView ? (
            <div className={`registeredRenderView${activeRenderView.group === "panorama" ? " notificationSpatialViewport" : ""}${notificationsOpen ? " withNotifications" : ""}`}>
              {activeRenderView.render({
                onConfigureElement: (id, action) => onEditComposition(action, id),
                compositionId: activeCompositionId,
                initialViewBounds,
                autoFrameNotification: hasRequestedFrame,
                compositionName,
                elements,
                elementTypesById,
                viewSettings,
                activeNotification,
                activeNotificationRenderer,
                notificationCameraSources,
                onClearNotification: clearSelection,
                onElementActivated: handleElementActivated,
                onOpenImage: (args) => {
                  setImageModal({
                    url: args.url,
                    title: args.title ?? t("core.ui.image_preview"),
                    subtitle: args.subtitle,
                  });
                },
              })}
            </div>
          ) : renderMode === "streams" ? (
            <StreamsDashboard notificationPending={Boolean(activeNotificationId && !activeNotification)} notificationCameraSources={notificationCameraSources} videoSetup={videoSetup} uiVisible={streamsOverlayVisible} isActive={renderMode === "streams"} />
          ) : renderMode === "camera-live" ? (
            <StreamsDashboard
              notificationPending={Boolean(activeNotificationId && !activeNotification)}
              notificationCameraSources={notificationCameraSources}
              videoSetup={videoSetup}
              uiVisible={streamsOverlayVisible}
              isActive={renderMode === "camera-live"}
              embedded={true}
              liveViewId={selectedCameraLiveViewId || "__toposync-no-camera-selected__"}
              defaultContext="large"
            />
          ) : (
            <div className="viewportRoot mainViewportLoadingRoot">
              <div className="mainViewportLoadingCard">
                <div className="mainViewportLoadingText">
                  {t("core.ui.render_modal.option_unavailable")}
                </div>
              </div>
            </div>
          )}
        </>
      )}

      <div
        className={[
          "overlayTopRight",
          isLiveCameraRenderMode(renderMode) ? "streamsOverlayAutoHide" : "",
          isLiveCameraRenderMode(renderMode) && !streamsOverlayVisible ? "isHidden" : "isVisible",
        ]
          .filter(Boolean)
          .join(" ")}
      >
        <button
          ref={viewSelector}
          className="chipButton mainSelectorButton"
          type="button"
          aria-label={`${t("core.ui.rendering")}: ${renderButtonLabel}`}
          title={`${t("core.ui.rendering")}: ${renderButtonLabel}`}
          onClick={event => {
            event.currentTarget.focus({ preventScroll: true });
            setIsRenderModalOpen(true);
          }}
        >
          {activity && <span className="compactViewIcon"><Icon name={renderMode === "metrics" ? "chart-line" : renderMode === "timeline" ? "timeline" : "images"} /><Icon name="chevron-down" /></span>}
          <span className="mainSelectorButtonText">{renderButtonLabel}</span>
        </button>
        {renderMode === "camera-live" ? !activeNotificationId && (
          <button
            className="chipButton mainSelectorButton"
            type="button"
            aria-label={`${t("core.ui.camera_live.selector_label", {}, "Camera")}: ${cameraLiveButtonLabel}`}
            title={`${t("core.ui.camera_live.selector_label", {}, "Camera")}: ${cameraLiveButtonLabel}`}
            onClick={event => {
              event.currentTarget.focus({ preventScroll: true });
              setIsCameraLiveModalOpen(true);
            }}
          >
            <span className="mainSelectorButtonText">{cameraLiveButtonLabel}</span>
          </button>
        ) : activeRenderView?.toolbarSelector ? (
          (!(activeNotificationId && activeRenderView.group === "cameras") || activeRenderView.toolbarSelector.supportsNotificationFocus) &&
            activeRenderView.toolbarSelector.renderTrigger({ open: () => setIsRenderViewSelectorOpen(true), notificationCameraSources })
        ) : !activity && renderMode !== "streams" ? (
          <button
            className="chipButton mainSelectorButton"
            type="button"
            aria-label={`${t("core.ui.composition")}: ${compositionButtonLabel}`}
            title={`${t("core.ui.composition")}: ${compositionButtonLabel}`}
            onClick={event => {
              event.currentTarget.focus({ preventScroll: true });
              setIsCompositionModalOpen(true);
            }}
          >
            <span className="mainSelectorButtonText">{compositionButtonLabel}</span>
          </button>
        ) : null}
        {!onReturnFromHistory && <>
          <PeriodControl filter={filter} setFilter={changePeriod} referenceSecond={periodReference?.second} />
          {activeNotificationId && <button type="button" className="chipButton clearNotificationFocus"
            aria-label={t("core.ui.notifications.clear")} title={t("core.ui.notifications.clear")}
            onClick={event => {
              event.currentTarget.parentElement?.querySelector<HTMLButtonElement>(".activityPeriod")?.focus({ preventScroll: true });
              clearSelection();
            }}>
            <Icon name="filter" /><span>{t("core.ui.notifications.onlySelected")}</span><Icon name="xmark" />
          </button>}
          {activeNotification?.type === "occurrences.activity" && !notificationsOpen && !isNotificationDetailsOpen && (
            <button type="button" className="iconButton openSelectedActivity" aria-label={t("activity.sequence")}
              title={t("activity.sequence")} onClick={() => {
                setIsNotificationDetailsOpen(true);
              }}><Icon name="film" /></button>
          )}
          <SpatialActivityButton />
          {!isNotificationDetailsOpen && previewSpace}
          {!live && (isLiveCameraRenderMode(renderMode) || activeRenderView?.group === "cameras" || activeRenderView?.group === "panorama") &&
            <span className="liveVideoLabel"><Icon name="video" />{t("core.ui.activity.live")}</span>}
          {canReadPipelines && (renderMode === "streams" || activeRenderView?.group === "panorama" || activeRenderView?.group === "cameras" ||
            (renderMode === "camera-live" && (activeNotificationId || selectedCameraLiveView?.camera_id))) &&
            <LiveCaptures key={JSON.stringify([renderMode, selectedCameraLiveViewId, filter.period])} timeRange={filter.timeRange} live={live}
              activeNotificationId={activeNotificationId}
              cameraId={renderMode === "camera-live" && !activeNotificationId ? selectedCameraLiveView?.camera_id : null}
              onOpenNotification={openCaptureNotice} />}
        </>}
        {newLiveAlerts > 0 && !live && <button className="chipButton activityNewAlerts" type="button"
          title={t("core.ui.notifications.period.live", { period: t(`core.ui.notifications.period.${lastLivePeriod.preset}`) })} onClick={() => {
            const period = lastLivePeriod;
            changePeriod(previous => ({ ...previous, period, timeRange: resolveNotificationPeriod(period) }));
          }} aria-label={t("core.ui.notifications.period.newAlerts", { count: newLiveAlerts })}>
          <Icon name="bell" />
          <span className="newAlertsLabel">{t("core.ui.notifications.period.newAlerts", { count: newLiveAlerts })}</span>
          <span className="newAlertsCount">+{newLiveAlerts}</span>
        </button>}
        {!activity && collectionButtons}
        {combineActions && <button className="iconButton openMainActions" type="button" title={actionsLabel}
          aria-label={actionsLabel} aria-haspopup="dialog" onClick={() => setActionsOpen(true)}><Icon name="gear" /></button>}
        <button
          className={combineActions ? "iconButton expandedMainAction" : "iconButton"}
          type="button"
          aria-label={t("core.ui.settings.aria")}
          onClick={onOpenSettings}
        >
          <Icon name="gear" />
        </button>
        <button
          className="iconButton"
          type="button"
          aria-label={t("core.ui.pipelines.title")}
          title={t("core.ui.pipelines.title")}
          onClick={onOpenPipelines}
        >
          <Icon name="diagram-project" />
        </button>
        {sceneActions && <PipelineInspectionPanel />}
        {addCamera && <button className="chipButton mainAddCamera expandedMainAction" type="button"
          aria-label={t("core.ui.empty.camera")} title={t("core.ui.empty.camera")} onClick={addCamera}>
          <Icon name="video" /> <span>{t("core.ui.empty.camera")}</span>
        </button>}
        {sceneActions && canEditComposition && <button className="iconButton iconButtonPrimary expandedMainAction"
          type="button" aria-label={t("core.actions.edit")} title={t("core.actions.edit")} onClick={() => onEditComposition()}>
          <Icon name="pen-to-square" />
        </button>}
        {combineActions && <Modal open={actionsOpen} title={actionsLabel} panelClassName="mainActions"
          onClose={() => setActionsOpen(false)}>
          <button className="button" type="button" onClick={() => { setActionsOpen(false); onOpenSettings(); }}>
            <Icon name="gear" />{t("core.ui.settings.aria")}
          </button>
          {addCamera && <button className="button" type="button" onClick={() => { setActionsOpen(false); addCamera(); }}>
            <Icon name="video" />{t("core.ui.empty.camera")}
          </button>}
          {canEditComposition && <button className="button" type="button" onClick={() => { setActionsOpen(false); onEditComposition(); }}>
            <Icon name="pen-to-square" />{t("core.actions.edit")} · {compositionButtonLabel}
          </button>}
        </Modal>}
      </div>

      <div
        className={[
          "overlayLeft",
          notificationsOpen ? "isOpen" : "isCollapsed",
          isLiveCameraRenderMode(renderMode) ? "streamsOverlayAutoHide" : "",
          isLiveCameraRenderMode(renderMode) && !streamsOverlayVisible ? "isHidden" : "isVisible",
        ]
          .filter(Boolean)
          .join(" ")}
      >
        {notificationsOpen ? (
          <div className="rail railNotifications" role="region" aria-label={t("core.ui.notifications")}
            onKeyDown={event => {
              if (event.key !== "Escape" || event.defaultPrevented || !event.currentTarget.contains(event.target as Node)) return;
              if (onReturnFromHistory || isNotificationDetailsOpen || isFilterPopoverOpen) return;
              event.stopPropagation();
              focusAfterToggle.current = true;
              setNotificationsOpen(false);
            }}>
            <div className="railHeader">
              {renderMode === "geographic" && <button type="button" className="iconButton geographicListToggle" aria-expanded={notificationsExpanded}
                aria-label={t(notificationsExpanded ? "core.map.events_compact" : "core.map.events_expand")} onClick={() => setNotificationsExpanded(value => !value)}><Icon name={notificationsExpanded ? "chevron-down" : "chevron-up"} /></button>}
              <div className="railTitle" role="heading" aria-level={2}>{isFlowHistory ? (locale.startsWith("pt") ? "Detecções do fluxo" : "Flow detections") : t("core.ui.notifications")}</div>
              <div className="row">
                <button
                  className={["iconButton", isNotificationDetailsOpen ? "iconButtonPrimary" : ""].filter(Boolean).join(" ")}
                  type="button"
                  aria-label={t("core.ui.notifications.details.aria_open", {}, "Open selected notification details")}
                  title={t("core.ui.notifications.details.open", {}, "Open details")}
                  onClick={() => {
                    if (!activeNotification) return;
                    setNotificationImageIndex(0);
                    setIsNotificationDetailsOpen(true);
                    if (!onReturnFromHistory && activeNotification.type === "occurrences.activity") setNotificationsOpen(false);
                  }}
                  disabled={!activeNotification}
                >
                  <Icon name="circle-info" />
                </button>



                {!onReturnFromHistory && <button
                  ref={filterButtonRef}
                  className={["iconButton", filterRestrictive ? "iconButtonPrimary" : ""].filter(Boolean).join(" ")}
                  type="button"
                  aria-label={t("core.ui.notifications.search_entry")}
                  title={t("core.ui.notifications.filterAlerts")}
                  aria-expanded={isFilterPopoverOpen}
                  onClick={openNotificationSearch}
                >
                  <Icon name="magnifying-glass" />
                </button>}
                <button
                  ref={collapseButton}
                  className="iconButton notificationsCollapseButton"
                  type="button"
                  aria-label={isFlowHistory && isNotificationDetailsOpen ? t("core.ui.notifications.aria_close") : closeHistoryLabel}
                  title={closeHistoryLabel}
                  onClick={onReturnFromHistory ?? (() => { focusAfterToggle.current = true; setNotificationsOpen(false); })}
                >
                  <Icon name="chevron-left" />
                </button>
              </div>
            </div>

            {renderMode === "geographic" && <div className="geographicSelection">
              {activeNotification ? <>
                <button type="button" className="geographicSelectionDetails" ref={mapSelection} onClick={() => setIsNotificationDetailsOpen(true)}>
                  {selectedThumbnail && !failedNotificationImageUrls.has(selectedThumbnail.trim()) && <PreviewImage observe url={selectedThumbnail} onFailed={markNotificationImageFailed} />}
                  <span><strong>{notificationTitle(activeNotification)}</strong><time>{formatDateTimeShort(locale, activeNotification.createdAt ?? activeNotification.updatedAt)}</time>
                    <small>{t(visibleNotifications.some(item => item.id === activeNotification.id) ? "core.map.selected_event" : "core.map.selected_outside_results")}</small></span>
                </button>
                {renderNotificationSpatialStatus(activeNotification)}
              </> : <button type="button" className="chipButton" onClick={() => setNotificationsExpanded(true)}>{t("core.map.select_event")}</button>}
              {filterRestrictive && <button type="button" className="geographicFilterSummary" onClick={openNotificationSearch}><Icon name="filter" /> {t("core.ui.notifications.active_filters")}</button>}
            </div>}
            <div
              className="railScroll"
              ref={notificationScrollRef}
              onScroll={event => { noticeReading.current.top = event.currentTarget.scrollTop; }}
              onPointerDown={noteNotificationPaginationUserEngagement}
              onTouchStart={noteNotificationPaginationUserEngagement}
              onWheel={noteNotificationPaginationUserEngagement}
            >
              <div className="notificationContext">
                {!onReturnFromHistory && <div className="alertSummary">
                  <div className="alertReadRow">
                    <span>{noticeSummary}</span>
                    {canMarkNotificationsViewed && notificationsCount.unread_total > 0 &&
                      <button type="button" className="chipButton markAlertResults" onClick={onNotificationsViewed}
                        disabled={markingNotificationsViewed}>
                        <Icon name={markingNotificationsViewed ? "spinner" : "check-double"} />
                        {t("core.ui.notifications.markResults")}
                      </button>}
                  </div>
                  {hasRepetitions && <label className="foldAlertToggle">
                    <input type="checkbox" checked={foldAlerts} onChange={event => setFoldAlerts(event.currentTarget.checked)} />
                    {t("core.ui.notifications.grouping")}
                  </label>}
                  {notificationsSelectionChanged && <span role="alert">{t("core.ui.notifications.selectionChanged")}</span>}
                  {notificationsViewedError && <span role="alert">{t("core.ui.notifications.readFailed")}</span>}

                </div>}
                {filterRestrictive ? <div className="notificationsActiveFilters" role="group" aria-label={t("core.ui.notifications.active_filters")}>
                  <span className="notificationsActiveFiltersTitle">{t("core.ui.notifications.active_filters")}</span>
                  {filter.priorities.length < ALL_PRIORITIES.length && <button type="button" className="chipButton notificationsActiveFilter" onClick={openNotificationSearch}>{t("core.ui.notifications.active_priorities", { priorities: filter.priorities.map(priority => t(`core.ui.notifications.filter.priority.${priority}`)).join(", ") || t("core.ui.notifications.filter.none") })}</button>}
                  {filter.query.trim() && <button type="button" className="chipButton notificationsActiveFilter" onClick={openNotificationSearch}>{t("core.ui.notifications.filter.search")}: {filter.query.trim()}</button>}
                  {filter.period && !filter.timeRange?.rollingSeconds && filter.period.preset !== "all" && <button type="button" className="chipButton notificationsActiveFilter" onClick={openNotificationSearch}>
                    {t("core.ui.notifications.period.title")}: {t(`core.ui.notifications.period.${filter.period.preset}`)}
                    {filter.period.preset === "custom" && <> · {formatCustomPeriod(filter.period, locale)}</>}
                  </button>}
                  {["camera_id", "area_id"].map((key, index) => filter.dataFilter?.[key] ? <button key={key} type="button" className="chipButton notificationsActiveFilter" onClick={openNotificationSearch}>
                    {t(`core.ui.notifications.location.${index === 0 ? "camera" : "area"}`)}: {locations.options[index]?.find(option => option.value === filter.dataFilter?.[key])?.label || t("core.ui.notifications.location.missing")}
                  </button> : null)}
                  {filter.extension && <button type="button" className="chipButton notificationsActiveFilter" onClick={openNotificationSearch}>
                    {notificationHistoryFilters.find(provider => provider.id === filter.extension?.id)?.renderSummary?.({ value: filter.extension.value }) ?? t("core.ui.notifications.extension_filter_active")}
                  </button>}
                  {filter.types.length > 0 && <button type="button" className="chipButton notificationsActiveFilter" onClick={openNotificationSearch}>{t("core.ui.notifications.filter.types")}: {filter.types.join(", ")}</button>}
                </div> : null}
              </div>
                {historyReturnId || isFilterPopoverOpen ? <div className="notificationsSearchEntry">
                  {historyReturnId && <button type="button" className="chipButton" disabled={notificationsLoading} onClick={() => void returnToHistoryOrigin()}>{t("core.ui.notifications.return_to_original")}</button>}

                  {isFilterPopoverOpen ? (
                    <Modal open title={t("core.ui.notifications.filterAlerts")} onClose={() => setIsFilterPopoverOpen(false)} panelStyle={{ width: "min(560px, calc(100vw - 28px))" }}><div className="notificationsSearchContent">
                      <div className="notificationsFilterSection">
                        <label className="notificationsFilterSectionTitle" htmlFor="notificationsFilterSearch">
                          {t("core.ui.notifications.filter.search", {}, "Search")}
                        </label>
                        <input
                          id="notificationsFilterSearch"
                          type="search"
                          className="notificationsFilterSearch"
                          placeholder={t("core.ui.notifications.filter.search_placeholder", {}, "Words, camera or area")}
                          aria-describedby="notificationsSearchMode"
                          value={filter.query}
                          onChange={(e) => setFilter((prev) => ({ ...prev, query: e.target.value }))}
                        />
                      </div>

                      <label className="notificationsFilterSection">
                        <span className="notificationsFilterSectionTitle">{t("core.ui.notifications.filter.method")}</span>
                        <select className="notificationsFilterSearch" value={filter.semantic === "visual" ? "visual" : filter.semantic ? "text" : "literal"}
                          onChange={(event) => setFilter((previous) => ({ ...previous, semantic: event.target.value === "visual" ? "visual" : event.target.value === "text" }))}>
                          <option value="literal">{t("core.ui.notifications.filter.literal")}</option>
                          <option value="text">{t("core.ui.notifications.filter.semantic")}</option>
                          <option value="visual">{t("core.ui.notifications.filter.visual")}</option>
                        </select>
                      </label>
                      {filter.semantic === "visual" ? <VisualHistoryPreparation onReady={onNotificationsSearchRefresh} /> : null}
                      {(filter.extension || ((filter.semantic || timeRange) && filter.query.trim())) ? (
                        <button type="button" className="chipButton" disabled={notificationsLoading} onClick={onNotificationsSearchRefresh}>
                          {t("core.ui.notifications.filter.refresh_search")}
                        </button>
                      ) : null}
                      <p id="notificationsSearchMode" className="muted" role="status">
                        {filter.timeRange ? t("core.ui.notifications.period.precedence") : timezoneRequired ? t("core.ui.notifications.filter.timezone_required") : notificationsSearchStatus?.mode === "semantic_visual"
                          ? visualSearchMessage
                          : notificationsSearchStatus?.mode === "semantic_text"
                          ? t("core.ui.notifications.filter.semantic_scope", { limit: notificationsSearchStatus.scope_limit ?? 250, pending: notificationsSearchStatus.pending ?? 0 })
                          : notificationsSearchStatus?.status === "degraded"
                            ? t("core.ui.notifications.filter.semantic_fallback")
                            : t("core.ui.notifications.filter.search_mode")}
                      </p>


                      <div className="notificationsFilterSection">
                        <div className="notificationsFilterSectionTitle">
                          {t("core.ui.notifications.filter.priority", {}, "Priority")}
                        </div>
                        <div className="notificationsFilterChips">
                          {ALL_PRIORITIES.map((prio) => {
                            const enabled = filter.priorities.includes(prio);
                            const count = notificationsCount.by_priority[prio];
                            const label = t(`core.ui.notifications.filter.priority.${prio}`, {}, prio);
                            return (
                              <button
                                key={prio}
                                type="button"
                                className={["notificationsFilterChip", `prio_${prio}`, enabled ? "isEnabled" : ""].filter(Boolean).join(" ")}
                                onClick={() => togglePriorityFilter(prio)}
                                aria-pressed={enabled}
                                aria-disabled={enabled && filter.priorities.length === 1}
                              >
                                <span className={["notificationPriorityDot", prio === "high" ? "isHigh" : prio === "low" ? "isLow" : "isMedium"].join(" ")} aria-hidden="true" />
                                <span>{label}</span>
                                {enabled && !notificationsLoading && !notificationsError && count != null && <span className="notificationsFilterChipCount">{count > 999 ? "999+" : count}</span>}
                              </button>
                            );
                          })}
                        </div>
                      </div>

                      <span className="muted">{t(countIsPartial ? "core.ui.notifications.location.loadedTotals" : "core.ui.notifications.location.global_totals")}</span>
                      {notificationHistoryFilters.map(provider => <React.Fragment key={provider.id}>{provider.render({
                        value: filter.extension?.id === provider.id ? filter.extension.value : null,
                        onChange: value => setFilter(previous => ({ ...previous, extension: value ? { id: provider.id, value } : undefined })),
                      })}</React.Fragment>)}
                      {filter.extension && !notificationHistoryFilters.some(provider => provider.id === filter.extension?.id) ? <button type="button" className="chipButton" onClick={() => setFilter(previous => ({ ...previous, extension: undefined }))}>{t("core.ui.notifications.filter.unavailable_selection")}</button> : null}
                      <HistoryPeriodFilter key={periodResetRevision} filter={filter} setFilter={changePeriod} />
                      <HistoryLocationFilter filter={filter} setFilter={setFilter} locations={locations} />

                      {historyAssistants.map(assistant => <button type="button" className="chipButton" key={assistant.id} onClick={() => setHistoryAssistantId(assistant.id)}>{resolveLocalizedString(assistant.name)}</button>)}
                      {!historyAssistants.length ? <p className="muted">{t("core.ui.notifications.assistant_unavailable")}</p> : null}

                      {availableTypes.length > 1 ? (
                        <div className="notificationsFilterSection">
                          <div className="notificationsFilterSectionTitle">
                            {t("core.ui.notifications.filter.types", {}, "Types")}
                          </div>
                          <div className="notificationsFilterTypeList">
                            {availableTypes.map((type) => {
                              const enabled = filter.types.length === 0 || filter.types.includes(type);
                              return (
                                <label key={type} className="notificationsFilterTypeRow">
                                  <input
                                    type="checkbox"
                                    checked={enabled}
                                    onChange={() => toggleTypeFilter(type)}
                                  />
                                  <span className="notificationsFilterTypeLabel">{type}</span>
                                </label>
                              );
                            })}
                          </div>
                          {filter.types.length > 0 ? (
                            <button
                              type="button"
                              className="notificationsFilterLink"
                              onClick={() => setFilter((prev) => ({ ...prev, types: [] }))}
                            >
                              {t("core.ui.notifications.filter.types_all", {}, "Show all types")}
                            </button>
                          ) : null}
                        </div>
                      ) : null}

                      <div className="notificationsFilterFooter">
                        <button
                          type="button"
                          className="notificationsFilterLink"
                          onClick={clearFilter}
                          disabled={!filterRestrictive && filter.period?.preset === defaultNotificationPeriod().preset}
                        >
                          {t("core.ui.notifications.filter.reset", {}, "Reset to defaults")}
                        </button>
                      </div>
                    </div></Modal>
                  ) : null}
                </div> : null}

              {historyReturnError && !openingAlert ? <p role="alert" className="cardBody">{t("core.ui.notifications.original_unavailable")}</p> : null}
              {notificationsError ? <div className="cardBody" role="alert">{t("core.ui.notifications.filter.load_error")} <button type="button" className="chipButton" onClick={onNotificationsSearchRefresh}>{t("core.ui.notifications.location.retry")}</button></div> : null}
              {notificationsHistoryChanged ? <div className="notificationsSearchEntry" role="status">
                {t("core.ui.notifications.history_changed")} <button type="button" className="chipButton" disabled={notificationsLoading} onClick={onNotificationsSearchRefresh}>{t("core.ui.notifications.filter.refresh_search")}</button>
              </div> : null}
              {timeSearchMessage && filter.query.trim() ? <div className="notificationsSearchEntry" role="status">{timeSearchMessage}</div> : null}
              {notificationsSearchStatus && !notificationsError && filter.semantic && filter.query.trim() && !timezoneRequired ? (
                <div className="cardBody" role="status">
                  {notificationsSearchStatus.mode === "semantic_visual"
                    ? visualSearchMessage
                    : notificationsSearchStatus.mode === "semantic_text"
                    ? t("core.ui.notifications.filter.semantic_summary", { limit: notificationsSearchStatus.scope_limit ?? 250, pending: notificationsSearchStatus.pending ?? 0 })
                    : notificationsSearchStatus.status === "degraded" ? t("core.ui.notifications.filter.semantic_fallback")
                      : t("core.ui.notifications.filter.search_mode")}
                </div>
              ) : null}
              {outside && visibleNotifications.length > 0 && <div className="notificationDivider" role="heading" aria-level={3}>
                {t("core.ui.notifications.inPeriod")}
              </div>}
              {visibleNotifications.length === 0 && !notificationsLoading && !notificationsError ? (
                outside && (outside.items.length > 0 || ongoingNotifications.length > 0) ? (
                  <div className="outsideEmpty" role="status">{t("core.ui.notifications.emptyPeriod")}</div>
                ) : <div className="card">
                  <div className="cardBody" style={{ display: "grid", gap: 12 }}>
                    <p role="status" style={{ margin: 0 }}>{t(filter.query.trim() ? "core.ui.notifications.search_empty"
                      : filterRestrictive ? "core.ui.notifications.filtered_empty" : "core.ui.notifications_empty")}</p>
                    {canReadPipelines && !onReturnFromHistory && renderMode !== "captures" && (
                      <button type="button" className="chipButton" onClick={() => {
                        setRenderMode("captures");
                        if (shouldAutoCloseNotificationsAfterSelect()) setNotificationsOpen(false);
                      }}>{t("core.ui.notifications.captureLink")}</button>
                    )}
                    {filterRestrictive ? (
                      <button type="button" className="chipButton" style={{ justifySelf: "start", minHeight: 44 }}
                        onClick={() => setFilter({ priorities: [...ALL_PRIORITIES], types: [], query: "", period: filter.period, timeRange: filter.timeRange })}>
                        {t("core.ui.notifications.show_all_events")}
                      </button>
                    ) : null}
                  </div>
                </div>
              ) : null}
              {renderLines(visibleNotifications, lines)}
              {notificationsHasMore && !notificationsLoading && !notificationsError &&
                <button type="button" className="chipButton moreAlerts" onClick={onLoadMoreNotifications}>{t("core.ui.notifications.more")}</button>}
              <div ref={notificationSentinelRef} />
              {notificationsLoading ? (
                <div className="card">
                  <div className="cardBody">{t("core.ui.loading")}</div>
                </div>
              ) : null}
              {outside && (ongoingNotifications.length > 0 || outside.items.length > 0 || outside.next || outside.failed ||
                outside.loading || (!outside.started && !notificationsLoading && !notificationsHasMore)) && <>
                <div ref={outsideDivider} className="notificationDivider outsideDivider" role="heading" aria-level={3}>
                  {t(live ? "core.ui.notifications.earlier" : "core.ui.notifications.otherTimes")}
                </div>
                {live && ongoingNotifications.length > 0 && <details className="repeatedAlerts ongoingAlerts">
                  <summary>
                    <Icon name="tower-broadcast" />
                    <span>
                      <strong>{t("core.ui.notifications.ongoing", { count: String(ongoingNotifications.length) + (ongoingTruncated ? "+" : "") })}</strong>
                      <small>{t("core.ui.notifications.previouslyStarted")}</small>
                    </span>
                    <Icon name="chevron-down" />
                  </summary>
                  {ongoingNotifications.map(item => (
                    <button type="button" className="card cardButton ongoingAlert" key={item.id} onClick={event => {
                      noticeTrigger.current = event.currentTarget;
                      onSelectNotification(item.id, item);
                      setIsNotificationDetailsOpen(true);
                    }}>
                      <strong>{notificationTitle(item)}</strong>
                      <time>{formatDateTimeShort(locale, item.createdAt, true)}</time>
                    </button>
                  ))}
                </details>}
                {outside.items.length > 0 && <div className="outsideNotifications">
                  {renderLines(outside.items, otherLines, true)}
                </div>}
                {outside.failed && <span className="cardBody" role="alert">{t("core.ui.notifications.outsideError")}</span>}
                {outside.loading ? <span className="cardBody" role="status">{t("core.ui.loading")}</span>
                  : (!outside.started || outside.failed || outside.next) && <button type="button" className="chipButton moreAlerts moreOutside"
                    onClick={() => void outside.load()}>{t(outside.failed ? "core.ui.notifications.location.retry" : "core.ui.notifications.moreOutside")}</button>}
              </>}
            </div>
            {!onReturnFromHistory && activeNotification && <div className="alertReadRow selectedAlert">
                <button className="chipButton" type="button" onClick={() => setIsNotificationDetailsOpen(true)}>{notificationTitle(activeNotification)}</button>
                <button type="button" className="iconButton" title={t("core.ui.notifications.backToPeriod")}
                  aria-label={t("core.ui.notifications.backToPeriod")} onClick={() => {
                    collapseButton.current?.focus({ preventScroll: true });
                    clearSelection();
                  }}><Icon name="xmark" /></button>
              </div>}
          </div>
        ) : (
          <div className="notificationsCollapsedRail">
            <button
              className="iconButton notificationsToggleButton"
              ref={notificationsToggleRef}
              type="button"
              aria-label={t("core.ui.notifications.aria_open", {}, "Open notifications")}
              title={noticeSummary}
              aria-description={noticeSummary}
              onClick={() => {
                focusAfterToggle.current = true;
                if (activeNotification?.type === "occurrences.activity") setIsNotificationDetailsOpen(false);
                if (renderMode === "geographic") setNotificationsExpanded(true);
                setNotificationsOpen(true);
              }}
            >
              <Icon name="bell" />
            </button>
            <span className="notificationsToggleBadge" aria-hidden="true" data-unread={notificationsCount.unread_total > 0}>{badgeLabel}</span>
          </div>
        )}
      </div>

      {openingAlert && <div className="captureNoticeStatus" role="status">{t("core.ui.loading")}</div>}
      {historyReturnError && !notificationsOpen && <div className="captureNoticeStatus" role="alert">
        {t("core.ui.notifications.original_unavailable")}
        <button type="button" className="iconButton" aria-label={t("core.modal.aria.close")} onClick={() => setHistoryReturnError(false)}><Icon name="xmark" /></button>
      </div>}
      {showCompositionHint && elements.length === 0 ? (
        <div className="emptyHint">
          <div className="card">
            <div className="cardTitle">{t("core.ui.empty_title")}</div>
            {(canEditComposition || onAddCamera) && <div className="toolbarActions">
              {canEditComposition && <button className="primaryButton" type="button" onClick={() => onEditComposition()}>{t("core.ui.empty.room")}</button>}
              {onAddCamera && <button className="chipButton mainAddCamera" type="button" aria-label={t("core.ui.empty.camera")} title={t("core.ui.empty.camera")} onClick={onAddCamera}>{t("core.ui.empty.camera")}</button>}
            </div>}
          </div>
        </div>
      ) : null}

      <Modal
        open={isRenderModalOpen}
        title={t("core.ui.render_modal.title")}
        onClose={() => setIsRenderModalOpen(false)}
      >
        <div className="choiceList">
          {canReadPipelines && !onReturnFromHistory && <>
            <h3 className="renderViewGroupTitle">{t("core.ui.activity.group")}</h3>
            {ACTIVITY_MODES.map(mode => (
              <button key={mode} type="button" aria-current={renderMode === mode ? "true" : undefined}
                className={`choiceItem${renderMode === mode ? " isSelected" : ""}`}
                onClick={() => chooseRenderMode(mode)}>
                <span className="choiceTitle">{renderMode === mode && <Icon name="check" />} {t(`core.ui.render_modal.option_${mode}.title`)}</span>
                <span className="choiceDesc">{t(`core.ui.render_modal.option_${mode}.desc`)}</span>
              </button>
            ))}
          </>}
          {(["space", "cameras", "panorama"] as const).map(group => {
            const views = orderedRenderViews.filter(view => (view.group ?? "space") === group);
            const builtins = group === "space" ? ["geographic", "3d", "2d", "vector2d"]
              : group === "cameras" ? (streamingAvailability === "unavailable" ? ["streams"] : ["streams", "camera-live"]) : [];
            if (!views.length && !builtins.length) return null;
            return <React.Fragment key={group}>
              <h3 className="renderViewGroupTitle">{t(`core.map.${group === "panorama" ? "projection" : group === "cameras" ? "camera" : "space"}_group`)}</h3>
              {builtins.map(mode => <button key={mode} type="button" aria-current={renderMode === mode ? "true" : undefined} className={`choiceItem${renderMode === mode ? " isSelected" : ""}`}
                onClick={() => chooseRenderMode(mode)}>
                <span className="choiceTitle">{renderMode === mode && <Icon name="check" />} {t(mode === "geographic" ? "core.map.map" : `core.ui.render_modal.option_${mode.replace("-", "_")}.title`)}</span>
                <span className="choiceDesc">{t(mode === "geographic" ? "core.map.render_description" : `core.ui.render_modal.option_${mode.replace("-", "_")}.desc`)}</span>
              </button>)}
              {views.map(view => {
                const availability = view.availability?.({ elements });
                return <div key={view.id} className="renderViewOption">
                  <button type="button" aria-current={renderMode === view.id ? "true" : undefined} className={`choiceItem${renderMode === view.id ? " isSelected" : ""}`} disabled={availability?.available === false}
                    onClick={() => chooseRenderMode(view.id)}>
                    <span className="choiceTitle">{renderMode === view.id && <Icon name="check" />} {renderViewText(view.name, view.id)}</span>
                    <span className="choiceDesc">{renderViewText(view.description, "")}</span>
                  </button>
                  {availability && <div className="renderViewAvailability"><p className="muted">{renderViewText(availability.reason, "")}</p>
                    {!availability.available && canEditComposition && <button className="chipButton" type="button" onClick={() => { setIsRenderModalOpen(false); onEditComposition(availability.initialAction, availability.elementId); }}>{t("core.actions.edit")}</button>}
                  </div>}
                </div>;
              })}
            </React.Fragment>;
          })}
        </div>
      </Modal>

      <CompositionSelectorModal
        canManage={canManageSpaces}
        requirePosition={renderMode === "geographic"}
        open={isCompositionModalOpen}
        compositions={compositions}
        activeCompositionId={activeCompositionId}
        onClose={() => setIsCompositionModalOpen(false)}
        onPosition={canEditComposition ? async id => {
          if (id !== activeCompositionId) await onActivateComposition(id);
          onEditComposition("georeference");
        } : undefined}
        onActivate={onActivateComposition}
        onImported={onRefreshCompositions}
        onCreate={onCreateComposition}
        onRename={onRenameComposition}
        onDelete={onDeleteComposition}
      />

      {activeRenderView?.toolbarSelector ? (
        <Modal
          open={isRenderViewSelectorOpen}
          title={renderViewText(activeRenderView.toolbarSelector.title, renderButtonLabel)}
          onClose={() => setIsRenderViewSelectorOpen(false)}
        >
          {activeRenderView.toolbarSelector.renderContent({ close: () => setIsRenderViewSelectorOpen(false) })}
        </Modal>
      ) : null}

      <Modal
        open={isCameraLiveModalOpen}
        title={t("core.ui.camera_live.modal_title", {}, "Camera")}
        onClose={() => setIsCameraLiveModalOpen(false)}
      >
        <div className="choiceList">
          {cameraLiveViewsError ? <div className="errorText">{cameraLiveViewsError}</div> : null}
          {cameraLiveViewsLoading ? (
            <div className="choiceItem" aria-disabled="true">
              <div className="choiceTitle">{t("core.ui.loading", {}, "Loading...")}</div>
            </div>
          ) : null}
          {!cameraLiveViewsLoading && enabledCameraLiveViews.length === 0 ? (
            <div className="choiceItem">
              <div className="choiceTitle">{t("core.ui.camera_live.empty_title")}</div>
              {videoSetup && <button className="chipButton" type="button" onClick={videoSetup.open}>{videoSetup.label}</button>}
            </div>
          ) : null}
          {enabledCameraLiveViews.map((liveView) => {
            const liveViewId = String(liveView.id || "").trim();
            const label = liveViewDisplayName(liveView, liveViewId);
            const description = String(liveView.camera_id || "").trim();
            return (
              <div
                key={liveViewId}
                className={["choiceItem", selectedCameraLiveViewId === liveViewId ? "isSelected" : ""].filter(Boolean).join(" ")}
                role="button"
                tabIndex={0}
                onClick={() => {
                  selectCameraLiveView(liveViewId, { remember: true });
                  setIsCameraLiveModalOpen(false);
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    selectCameraLiveView(liveViewId, { remember: true });
                    setIsCameraLiveModalOpen(false);
                  }
                }}
              >
                <div className="choiceTitle">{label}</div>
                {description && description !== label ? <div className="choiceDesc">{description}</div> : null}
              </div>
            );
          })}
        </div>
      </Modal>

      {historyAssistantId ? <Modal open title={t("core.ui.notifications.assistant_title")} onClose={() => setHistoryAssistantId(null)} panelStyle={{ width: "min(760px, calc(100vw - 28px))" }}>
        {timeSearchMessage && <p>{timeSearchMessage}</p>}
        {historyAssistants.find(item => item.id === historyAssistantId)?.render({
          query: filter.query, dataFilter: filter.dataFilter, selection: filter.extension,
          priorities: filter.priorities, types: filter.types, visual: filter.semantic === "visual",
          createdAfter: filter.timeRange?.createdAfter, createdBefore: filter.timeRange?.createdBefore,
          onOpenNotification: async id => {
            previousHistorySelection.current = activeNotificationId;
            await onOpenHistoryNotification(id);
            setIsNotificationDetailsOpen(true);
          },
        }) ?? <p role="status">{t("core.ui.notifications.assistant_unavailable")}</p>}
      </Modal> : null}

      {activeNotification?.type === "occurrences.activity" && (
        <ActivitySelection key={activeNotification.id} open={isNotificationDetailsOpen} onClose={closeNotificationDetails}
          title={notificationTitle(activeNotification)} outsidePeriod={<>{previewSpace}{outsidePeriod}</>} extensions={activeNotificationExtensionDetails}>
          {activeNotificationRenderer?.renderDetails?.(activeNotification)}
        </ActivitySelection>
      )}
      <Modal
        open={isNotificationDetailsOpen && activeNotification?.type !== "occurrences.activity"}
        title={t("core.ui.notifications.details.title", {}, "Notification details")}
        onClose={closeNotificationDetails}
        panelClassName="notificationDetailsModalPanel"
        bodyClassName="notificationDetailsModalBody"
      >
        {activeNotification ? (
          <div className="notificationDetailsRoot">
            <div className="notificationDetailsHeader">
              {previewSpace}
              {outsidePeriod}
              {isFlowHistory && <button className="chipButton" style={{ justifySelf: "start" }} type="button" onClick={onReturnFromHistory}>
                <Icon name="chevron-left" /> {closeHistoryLabel}
              </button>}
              <div className="notificationDetailsTitle">{notificationTitle(activeNotification)}</div>
              {activeNotificationSubtitle ? <div className="notificationDetailsSubtitle">{activeNotificationSubtitle}</div> : null}
              {activeNotification.description ? <div className="notificationDetailsDescription">{notificationDescription(activeNotification)}</div> : null}
              {renderNotificationSpatialStatus(activeNotification, "header")}
            </div>

            {activeNotificationRenderer?.renderDetails ? (
              activeNotificationRenderer.renderDetails(activeNotification)
            ) : null}
            {activeNotificationExtensionDetails}

            {activeNotificationImage ? (
              <div className="notificationGallery">
                <div className="notificationGalleryStage" data-single={activeNotificationImages.length === 1}>
                  <button
                    className="iconButton notificationGalleryNav"
                    type="button"
                    aria-label={t("core.ui.notifications.details.image_prev", {}, "Previous image")}
                    title={t("core.ui.notifications.details.image_prev", {}, "Previous image")}
                    onClick={showPrevNotificationImage}
                    disabled={activeNotificationImages.length <= 1}
                  >
                    <Icon name="chevron-left" />
                  </button>

                  <button
                    className="notificationGalleryImageButton"
                    type="button"
                    onClick={() => openFullscreenNotificationImage(notificationImageIndex)}
                    aria-label={t("core.ui.image_viewer.open", {}, "Open image fullscreen")}
                    title={t("core.ui.image_viewer.open", {}, "Open image fullscreen")}
                  >
                    <img
                      className="notificationGalleryImage"
                      src={activeNotificationImage.url}
                      alt=""
                      onError={() => markNotificationImageFailed(activeNotificationImage.url)}
                    />
                  </button>

                  <button
                    className="iconButton notificationGalleryNav"
                    type="button"
                    aria-label={t("core.ui.notifications.details.image_next", {}, "Next image")}
                    title={t("core.ui.notifications.details.image_next", {}, "Next image")}
                    onClick={showNextNotificationImage}
                    disabled={activeNotificationImages.length <= 1}
                  >
                    <Icon name="chevron-right" />
                  </button>
                </div>

                <div className="notificationGalleryCaption">
                  <span>{activeNotificationImage.label}</span>
                  <div className="notificationGalleryCounter">
                    {t(
                      "core.ui.notifications.details.image_counter",
                      { current: notificationImageIndex + 1, total: activeNotificationImages.length },
                      `${notificationImageIndex + 1} / ${activeNotificationImages.length}`,
                    )}
                  </div>
                </div>
                {activeNotificationImageMeta ? <div className="notificationGalleryMeta">{activeNotificationImageMeta}</div> : null}

                {activeNotificationImages.length > 1 ? (
                  <div className="notificationGalleryThumbs">
                    {activeNotificationImages.map((item, idx) => (
                      <button
                        key={item.id}
                        type="button"
                        className={["notificationGalleryThumbButton", idx === notificationImageIndex ? "isActive" : ""].filter(Boolean).join(" ")}
                        onClick={() => setNotificationImageIndex(idx)}
                        title={t("core.ui.notifications.details.image_counter", { current: idx + 1, total: activeNotificationImages.length })}
                        aria-label={t("core.ui.notifications.details.image_counter", { current: idx + 1, total: activeNotificationImages.length })}
                      >
                        <img
                          src={item.url}
                          alt=""
                          className="notificationGalleryThumbImage"
                          loading="lazy"
                          onError={() => markNotificationImageFailed(item.url)}
                        />
                      </button>
                    ))}
                  </div>
                ) : null}
              </div>
            ) : activeNotificationRenderer?.renderDetails || notificationDetailPanels.some(panel => panel.supports(activeNotification)) ? null : (
              <div className="cardBody">{t("core.ui.notifications.details.no_images", {}, "No images found for this detection.")}</div>
            )}

            <div className="notificationDetailsGrid">
              {activeNotificationDetails.filter(field => !field.technical).map((field) => (
                <div className="notificationDetailField" key={`${field.label}:${field.value}`}>
                  <div className="notificationDetailLabel">{field.label}</div>
                  <div className="notificationDetailValue">{field.value}</div>
                </div>
              ))}
            </div>

            {activeNotification.payload ? (
              <details className="notificationPayloadDetails">
                <summary>{t("core.ui.notifications.details.technical", {}, "Technical details")}</summary>
                {renderNotificationSpatialStatus(activeNotification, "technical")}
                <div className="notificationDetailsGrid">
                  {activeNotificationDetails.filter(field => field.technical).map(field => (
                    <div className="notificationDetailField" key={field.label}>
                      <div className="notificationDetailLabel">{field.label}</div>
                      <div className="notificationDetailValue">{field.value}</div>
                    </div>
                  ))}
                </div>
                <pre>{JSON.stringify(activeNotification.payload, null, 2)}</pre>
              </details>
            ) : null}
          </div>
        ) : (
          <div className="cardBody" role="status">{activeNotificationId ? t("core.ui.loading") : t("core.ui.notifications.details.no_selection", {}, "Select a notification to inspect it.")}</div>
        )}
      </Modal>

      <FullscreenImageViewer
        open={fullscreenNotificationImageOpen}
        items={fullscreenNotificationImageItems}
        index={fullscreenNotificationImageIndex}
        onIndexChange={setFullscreenNotificationImageIndex}
        onClose={() => setFullscreenNotificationImageOpen(false)}
        onImageError={markNotificationImageFailed}
      />

      <Modal
        open={isActionModalOpen}
        title={actionTitle}
        onClose={() => {
          setActiveElementId(null);
        }}
      >
        {activeElement ? (
          activeType?.renderActionModal ? (
            activeType.renderActionModal({
              element: activeElement,
              update: (patch) => updateElement(activeElement.id, patch),
              close: () => setActiveElementId(null),
              api,
            })
          ) : (
            <div className="cardBody">{t("core.ui.action_unavailable")}</div>
          )
        ) : null}
      </Modal>

      <Modal
        open={Boolean(imageModal)}
        title={imageModal?.title ?? t("core.ui.image_preview")}
        onClose={() => setImageModal(null)}
      >
        {imageModal?.subtitle ? <div className="cardMeta">{imageModal.subtitle}</div> : null}
        {imageModal?.url ? (
          <img
            src={imageModal.url}
            alt=""
            style={{
              width: "100%",
              maxHeight: "72vh",
              objectFit: "contain",
              borderRadius: "var(--radius-panel)",
              border: "1px solid var(--color-border-subtle)",
              background: "var(--color-surface-frost)",
              marginTop: imageModal.subtitle ? 12 : 0,
              display: "block",
            }}
          />
        ) : null}
      </Modal>
    </div>
    </SpatialActivityProvider>
  );
}
