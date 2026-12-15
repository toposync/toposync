import { DesktopSettings } from "../notifications/DesktopSettings";
import { isDesktop } from "../../util/desktopNotifications";
import { compositionErrorKey, FirstSpaceConflict } from "../compositionSession";
import { FirstSpacePanel, SpaceForm } from "../firstSteps";
import { guardHistory, replace, snapshotPathname, useSearch } from "../router";
import { useCompositionPositions } from "../geographic/useCompositionPositions";
import React, { useEffect, useMemo, useRef, useState } from "react";

import type { GraphicsQuality, HostApi, RenderViewDefinition, SettingsPanel, ThemeDefinition, WallHeightPreset } from "@toposync/plugin-api";

import {
  disableManagedExtension,
  enableManagedExtension,
  fetchExtensionManagementCatalog,
  installManualManagedExtension,
  installRecommendedManagedExtension,
  removeManagedExtension,
} from "../../util/api";
import type {
  AppSettings,
  AuthUser,
  Composition,
  CompositionSummary,
  ExtensionManagementCatalog,
  ExtensionManagementItem,
} from "../../util/api";
import { i18n, resolveLocalizedString } from "../../util/i18n";
import type { Viewport3DBackground } from "../../util/theme";

import { Icon } from "../Icon";

type Props = {
  firstSpacePending: boolean;
  canManageSpaces: boolean;
  canEditComposition: boolean;
  backendAvailable: boolean;
  api: HostApi;
  wallHeightPreset: WallHeightPreset;
  ghostWalls: boolean;
  graphicsQuality: GraphicsQuality;
  onSetWallHeightPreset: (preset: WallHeightPreset) => void;
  onSetGhostWalls: (enabled: boolean) => void;
  onSetGraphicsQuality: (quality: GraphicsQuality) => void;
  renderViews: RenderViewDefinition[];
  renderViewSettings: Record<string, Record<string, unknown>>;
  onPatchRenderViewSettings: (viewId: string, patch: Record<string, unknown>) => void;
  panels: SettingsPanel[];
  themes: ThemeDefinition[];
  themeId: string;
  onSetThemeId: (themeId: string) => void;
  viewport3dBackground: Viewport3DBackground;
  onSetViewport3dBackground: (value: Viewport3DBackground) => void;
  settings: AppSettings;
  onSetInstallationTimezone: (timezone: string | null) => Promise<void>;
  onPatchExtensionSettings: (extensionId: string, patch: Record<string, unknown>) => Promise<Record<string, unknown>>;
  extensionActivationDiagnostics: Record<string, string>;
  onOpenCollection: (id: string) => void;
  onOpenPipelines: () => void;
  onOpenProcessingServers: () => void;
  onOpenAccess: () => void;
  compositions: CompositionSummary[];
  activeCompositionId: string;
  onActivateComposition: (compositionId: string) => Promise<Composition>;
  onCreateComposition: (name: string) => Promise<Composition>;
  onRenameComposition: (compositionId: string, name: string) => Promise<Composition>;
  onDeleteComposition: (compositionId: string) => Promise<void>;
  onOpenCompositionEditor: (elementId?: string, initialAction?: string, toolId?: string, toolResourceId?: string) => void;
  canManageAccess: boolean;
  authUser: AuthUser | null;
  onLogout: () => Promise<void>;
  onClose: () => void;
};

const VIEW_PANEL_ID = "__view__";
const COMPOSITIONS_PANEL_ID = "__compositions__";
const CORE_PANEL_ID = "__core__";

const EXTENSIONS_PANEL_ID = "__extensions__";
const CAMERAS_PANEL_ID = "com.toposync.cameras";
const ACTIVE_PANEL_STORAGE_KEY = "toposync.settings.active_panel.v5";
const PRIMARY_SETTINGS_PANEL_IDS = new Set([COMPOSITIONS_PANEL_ID, CAMERAS_PANEL_ID]);

type ExitAction = `collection:${string}` | "close" | "history" | "pipelines" | "processing_servers" | "access" | "logout" | "composition_editor";

type SettingsEntry =
  | {
      kind: "core";
      id: string;
      icon: string;
      title: string;
      desc: string;
      render: () => React.ReactNode;
    }
  | {
      kind: "extension";
      id: string;
      icon: string;
      title: string;
      desc: string;
      panel: SettingsPanel;
    };

function loadActivePanelId(defaultId: string): string {
  const requestedPanelId = new URLSearchParams(window.location.search).get("panel")?.trim();
  if (requestedPanelId) return requestedPanelId;
  try {
    const raw = localStorage.getItem(ACTIVE_PANEL_STORAGE_KEY);
    if (raw && raw !== "__automatic__") return raw;
  } catch {
    // ignore
  }
  return defaultId;
}

function extensionStatusRank(status: ExtensionManagementItem["status"]): number {
  if (status === "active") return 0;
  if (status === "pending_restart") return 1;
  if (status === "disabled") return 2;
  if (status === "error") return 3;
  if (status === "not_installed") return 4;
  return 5;
}

function packageLabel(item: ExtensionManagementItem): string {
  return item.package || item.pip_spec || item.extension_id;
}

function settingsSaveError(extensionId: string, error: unknown, locale: string): string {
  if (extensionId !== CAMERAS_PANEL_ID) return error instanceof Error ? error.message : String(error);
  // Camera validation errors can include submitted URLs or credentials.
  const status = (error as { status?: number })?.status;
  const portuguese = locale === "pt-BR";
  if (status === 403) return portuguese
    ? "Você não tem permissão para salvar esta câmera."
    : "You don’t have permission to save this camera.";
  if (status === 409) return portuguese
    ? "Houve um conflito ao salvar. Confira a configuração da câmera antes de tentar novamente."
    : "A conflict prevented saving. Review the camera settings before trying again.";
  if (status === 422) return portuguese
    ? "Revise os dados da câmera e das fontes de vídeo antes de salvar."
    : "Check the camera and video source details before saving.";
  return portuguese
    ? "Não foi possível confirmar o salvamento da câmera. Seus dados continuam aqui. Tente novamente."
    : "Couldn’t confirm the camera was saved. Your changes are still here. Try again.";
}

export function SettingsScreen({
  backendAvailable,
  api,
  wallHeightPreset,
  ghostWalls,
  graphicsQuality,
  onSetWallHeightPreset,
  onSetGhostWalls,
  onSetGraphicsQuality,
  renderViews,
  renderViewSettings,
  onPatchRenderViewSettings,
  panels,
  themes,
  themeId,
  onSetThemeId,
  viewport3dBackground,
  onSetViewport3dBackground,
  settings,
  onSetInstallationTimezone,
  onPatchExtensionSettings,
  extensionActivationDiagnostics,
  onOpenCollection,
  onOpenPipelines,
  onOpenProcessingServers,
  onOpenAccess,
  compositions,
  activeCompositionId,
  onActivateComposition,
  onCreateComposition,
  onRenameComposition,
  onDeleteComposition,
  onOpenCompositionEditor,
  firstSpacePending,
  canManageSpaces,
  canEditComposition,
  canManageAccess,
  authUser,
  onLogout,
  onClose,
}: Props): React.ReactElement {
  const { t, locale, setLocale } = i18n.useI18n();
  const search = useSearch();
  const [activePanelId, setActivePanelId] = useState<string>(() => firstSpacePending ? COMPOSITIONS_PANEL_ID : loadActivePanelId(CORE_PANEL_ID));
  const compositionPositions = useCompositionPositions(!firstSpacePending && activePanelId === COMPOSITIONS_PANEL_ID);
  const [draftExtensions, setDraftExtensions] = useState<Record<string, Record<string, unknown>>>(() => settings.extensions ?? {});
  const [dirtyExtensions, setDirtyExtensions] = useState<Record<string, boolean>>({});
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveRevisions, setSaveRevisions] = useState<Record<string, number>>({});
  const [timezoneSaving, setTimezoneSaving] = useState(false);
  const [timezoneError, setTimezoneError] = useState(false);
  const installationTimezone = typeof settings.core?.timezone === "string" ? settings.core.timezone : "";
  const timezoneOptions = useMemo(() => {
    const supported = Intl as typeof Intl & { supportedValuesOf?: (key: string) => string[] };
    return [...new Set(["UTC", Intl.DateTimeFormat().resolvedOptions().timeZone, installationTimezone,
      ...(supported.supportedValuesOf?.("timeZone") ?? [])].filter(Boolean))].sort();
  }, [installationTimezone]);
  const [confirmDiscardOpen, setConfirmDiscardOpen] = useState(false);
  const [confirmExitOpen, setConfirmExitOpen] = useState(false);
  const [extensionCatalog, setExtensionCatalog] = useState<ExtensionManagementCatalog | null>(null);
  const [extensionCatalogLoading, setExtensionCatalogLoading] = useState(false);
  const [extensionQuery, setExtensionQuery] = useState("");
  const [extensionManualSpec, setExtensionManualSpec] = useState("");
  const [extensionActionId, setExtensionActionId] = useState<string | null>(null);
  const [extensionError, setExtensionError] = useState<string | null>(null);
  const [extensionNotice, setExtensionNotice] = useState<string | null>(null);
  const [newCompositionName, setNewCompositionName] = useState("");
  const [editingCompositionId, setEditingCompositionId] = useState<string | null>(null);
  const [editingCompositionName, setEditingCompositionName] = useState("");
  const [confirmDeleteCompositionId, setConfirmDeleteCompositionId] = useState<string | null>(null);
  const [compositionActionId, setCompositionActionId] = useState<string | null>(null);
  const [compositionError, setCompositionError] = useState<string | null>(null);
  const [pendingExitAction, setPendingExitAction] = useState<ExitAction | null>(null);
  const [pendingCompositionEditorId, setPendingCompositionEditorId] = useState<string | null>(null);
  const pendingCompositionElementId = useRef<string | undefined>(undefined);
  const pendingCompositionInitialAction = useRef<string | undefined>(undefined);
  const pendingTool = useRef<{ id?: string; resourceId?: string }>({});
  const [createdSpaceId, setCreatedSpaceId] = useState<string | null>(null);
  const lastSettingsRef = useRef<AppSettings>(settings);

  async function loadExtensionCatalog(): Promise<void> {
    if (!backendAvailable) {
      setExtensionCatalog(null);
      return;
    }
    setExtensionCatalogLoading(true);
    setExtensionError(null);
    try {
      setExtensionCatalog(await fetchExtensionManagementCatalog());
    } catch (err) {
      setExtensionError(err instanceof Error ? err.message : String(err));
    } finally {
      setExtensionCatalogLoading(false);
    }
  }

  useEffect(() => {
    if (firstSpacePending || !backendAvailable) {
      setExtensionCatalog(null);
      return;
    }
    let cancelled = false;

    async function run(): Promise<void> {
      setExtensionCatalogLoading(true);
      setExtensionError(null);
      try {
        const catalog = await fetchExtensionManagementCatalog();
        if (!cancelled) setExtensionCatalog(catalog);
      } catch (err) {
        if (!cancelled) setExtensionError(err instanceof Error ? err.message : String(err));
      } finally {
        if (!cancelled) setExtensionCatalogLoading(false);
      }
    }

    void run();
    return () => {
      cancelled = true;
    };
  }, [backendAvailable, firstSpacePending]);

  const orderedPanels = useMemo(() => {
    const list = [...panels];
    list.sort((a, b) => resolveLocalizedString(a.name).localeCompare(resolveLocalizedString(b.name)));
    return list;
  }, [panels, locale]);

  const sortedCompositions = useMemo(
    () => [...compositions].sort((a, b) => a.name.localeCompare(b.name, locale)),
    [compositions, locale],
  );

  const renderViewsWithSettings = useMemo(
    () =>
      renderViews
        .filter((view) => Boolean(view.renderSettings))
        .sort((a, b) => (a.order ?? 1000) - (b.order ?? 1000) || resolveLocalizedString(a.name).localeCompare(resolveLocalizedString(b.name), locale)),
    [locale, renderViews],
  );

  const canDeleteComposition = canManageSpaces && compositions.length > 1;

  const dirtyExtensionIds = useMemo(() => {
    return Object.entries(dirtyExtensions)
      .filter(([, dirty]) => Boolean(dirty))
      .map(([id]) => id)
      .sort((a, b) => a.localeCompare(b));
  }, [dirtyExtensions]);

  const hasUnsavedChanges = dirtyExtensionIds.length > 0;

  useEffect(() => {
    const ids = new Set(compositions.map((composition) => composition.id));
    if (editingCompositionId && !ids.has(editingCompositionId)) {
      setEditingCompositionId(null);
      setEditingCompositionName("");
    }
    if (confirmDeleteCompositionId && !ids.has(confirmDeleteCompositionId)) {
      setConfirmDeleteCompositionId(null);
    }
  }, [compositions, confirmDeleteCompositionId, editingCompositionId]);

  const entries = useMemo<SettingsEntry[]>(() => {
    const viewEntry: SettingsEntry = {
      kind: "core",
      id: VIEW_PANEL_ID,
      icon: "sliders",
      title: t("core.ui.settings.sections.view"),
      desc: t("core.ui.settings.sections.view_desc"),
      render: () => (
        <div>
          <div className="modalSectionTitle">{t("core.ui.settings.theme")}</div>
          <div className="choiceList">
            {themes.map((opt) => {
              const selected = themeId === opt.id;
              const title = resolveLocalizedString(opt.name);
              const desc = opt.description ? resolveLocalizedString(opt.description) : "";
              return (
                <div
                  key={opt.id}
                  className={["choiceItem", selected ? "isSelected" : ""].join(" ")}
                  role="button"
                  tabIndex={0}
                  onClick={() => onSetThemeId(opt.id)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") onSetThemeId(opt.id);
                  }}
                >
                  <div className="choiceTitle">{title}</div>
                  {desc ? <div className="choiceDesc">{desc}</div> : null}
                </div>
              );
            })}
          </div>

          <div className="sectionDivider" />

          <div className="modalSectionTitle">{t("core.ui.view_settings.wall_height")}</div>
          <div className="choiceList">
            {(
              [
                { id: "low", title: t("core.ui.wall_height.low"), desc: t("core.ui.wall_height.low_desc") },
                { id: "medium", title: t("core.ui.wall_height.medium"), desc: t("core.ui.wall_height.medium_desc") },
                { id: "high", title: t("core.ui.wall_height.high"), desc: t("core.ui.wall_height.high_desc") },
              ] as const
            ).map((opt) => {
              const selected = wallHeightPreset === opt.id;
              return (
                <div
                  key={opt.id}
                  className={["choiceItem", selected ? "isSelected" : ""].join(" ")}
                  role="button"
                  tabIndex={0}
                  onClick={() => onSetWallHeightPreset(opt.id)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") onSetWallHeightPreset(opt.id);
                  }}
                >
                  <div className="choiceTitle">{opt.title}</div>
                  <div className="choiceDesc">{opt.desc}</div>
                </div>
              );
            })}
          </div>

          <div className="sectionDivider" />

          <div className="modalSectionTitle">{t("core.ui.view_settings.interactivity")}</div>
          <div className="choiceList">
            {(() => {
              const selected = Boolean(ghostWalls);
              return (
                <div
                  className={["choiceItem", selected ? "isSelected" : ""].join(" ")}
                  role="button"
                  tabIndex={0}
                  onClick={() => onSetGhostWalls(!selected)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") onSetGhostWalls(!selected);
                  }}
                >
                  <div className="choiceTitle">{t("core.ui.view_settings.ghost_walls")}</div>
                  <div className="choiceDesc">{t("core.ui.view_settings.ghost_walls_desc")}</div>
                </div>
              );
            })()}
          </div>

          <div className="sectionDivider" />

          <div className="modalSectionTitle">{t("core.ui.view_settings.graphics_quality")}</div>
          <div className="choiceList">
            {(
              [
                { id: "simplified", title: t("core.ui.graphics_quality.simplified"), desc: t("core.ui.graphics_quality.simplified_desc") },
                { id: "detailed", title: t("core.ui.graphics_quality.detailed"), desc: t("core.ui.graphics_quality.detailed_desc") },
              ] as const
            ).map((opt) => {
              const selected = (graphicsQuality ?? "simplified") === opt.id;
              return (
                <div
                  key={opt.id}
                  className={["choiceItem", selected ? "isSelected" : ""].join(" ")}
                  role="button"
                  tabIndex={0}
                  onClick={() => onSetGraphicsQuality(opt.id)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") onSetGraphicsQuality(opt.id);
                  }}
                >
                  <div className="choiceTitle">{opt.title}</div>
                  <div className="choiceDesc">{opt.desc}</div>
                </div>
              );
            })}
          </div>

          <div className="sectionDivider" />

          <div className="modalSectionTitle">{t("core.ui.settings.viewport3d_background")}</div>
          <div className="choiceList">
            {(
              [
                {
                  id: "paper",
                  title: t("core.ui.settings.viewport3d_background.paper"),
                  desc: t("core.ui.settings.viewport3d_background.paper_desc"),
                },
                {
                  id: "pure",
                  title: t("core.ui.settings.viewport3d_background.pure"),
                  desc: t("core.ui.settings.viewport3d_background.pure_desc"),
                },
                {
                  id: "night",
                  title: t("core.ui.settings.viewport3d_background.night"),
                  desc: t("core.ui.settings.viewport3d_background.night_desc"),
                },
              ] as const
            ).map((opt) => {
              const selected = viewport3dBackground === opt.id;
              return (
                <div
                  key={opt.id}
                  className={["choiceItem", selected ? "isSelected" : ""].join(" ")}
                  role="button"
                  tabIndex={0}
                  onClick={() => onSetViewport3dBackground(opt.id)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") onSetViewport3dBackground(opt.id);
                  }}
                >
                  <div className="choiceTitle">{opt.title}</div>
                  <div className="choiceDesc">{opt.desc}</div>
                </div>
              );
            })}
          </div>

          {renderViewsWithSettings.length > 0 ? (
            <>
              <div className="sectionDivider" />
              <div className="modalSectionTitle">{t("core.ui.settings.render_views")}</div>
              {renderViewsWithSettings.map((view) => {
                const renderSettings = view.renderSettings;
                if (!renderSettings) return null;
                return (
                  <div key={view.id} className="card" style={{ marginBottom: 12 }}>
                    <div className="cardTitle">{resolveLocalizedString(view.name)}</div>
                    {view.description ? <div className="cardBody">{resolveLocalizedString(view.description)}</div> : null}
                    <div style={{ marginTop: 12 }}>
                      {renderSettings({
                        i18n,
                        settings: renderViewSettings[view.id] ?? {},
                        updateSettings: (patch) => onPatchRenderViewSettings(view.id, patch ?? {}),
                      })}
                    </div>
                  </div>
                );
              })}
            </>
          ) : null}
        </div>
      ),
    };

    const compositionsEntry: SettingsEntry = {
      kind: "core",
      id: COMPOSITIONS_PANEL_ID,
      icon: "layer-group",
      title: t("core.ui.settings.sections.compositions"),
      desc: t("core.ui.settings.sections.compositions_desc"),
      render: () => renderCompositionsPanel(),
    };

    const coreEntry: SettingsEntry = {
      kind: "core",
      id: CORE_PANEL_ID,
      icon: "gear",
      title: t("core.ui.settings.sections.core"),
      desc: t("core.ui.settings.sections.core_desc"),
      render: () => (
        <div>
          {!backendAvailable ? (
            <div className="card">
              <div className="cardTitle">{t("core.ui.settings.backend_offline_title")}</div>
              <div className="cardBody">{t("core.ui.settings.backend_offline_desc")}</div>
            </div>
          ) : null}

          <div className="sectionDivider" />

          <label className="field">
            <span>{t("core.ui.settings.installation_timezone")}</span>
            <select className="input" value={installationTimezone} disabled={!backendAvailable || timezoneSaving}
              onChange={async (event) => {
                const value = event.currentTarget.value || null;
                setTimezoneSaving(true);
                setTimezoneError(false);
                try { await onSetInstallationTimezone(value); }
                catch { setTimezoneError(true); }
                finally { setTimezoneSaving(false); }
              }}>
              <option value="">{t("core.ui.settings.timezone_unset")}</option>
              {timezoneOptions.map((value) => <option key={value} value={value}>{value.replaceAll("_", " ")}</option>)}
            </select>
          </label>
          <p className="hint" role="status">{timezoneSaving ? t("core.ui.settings.timezone_saving") : t("core.ui.settings.timezone_help")}</p>
          {timezoneError ? <p role="alert">{t("core.ui.settings.timezone_error")}</p> : null}

          <div className="modalSectionTitle">{t("core.ui.settings.language")}</div>
          <div className="choiceList">
            {(
              [
                { id: "pt-BR", title: t("core.ui.settings.language.pt"), desc: t("core.ui.settings.language.pt_desc") },
                { id: "en", title: t("core.ui.settings.language.en"), desc: t("core.ui.settings.language.en_desc") },
              ] as const
            ).map((opt) => {
              const selected = locale === opt.id;
              return (
                <div
                  key={opt.id}
                  className={["choiceItem", selected ? "isSelected" : ""].join(" ")}
                  role="button"
                  aria-pressed={selected}
                  tabIndex={0}
                  onClick={() => setLocale(opt.id)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      setLocale(opt.id);
                    }
                  }}
                >
                  <div className="choiceTitle" lang={opt.id}>{opt.title}</div>
                  <div className="choiceDesc">{opt.desc}</div>
                </div>
              );
            })}
          </div>

          <div className="sectionDivider" />

          <div className="modalSectionTitle">{t("core.ui.auth.session.title")}</div>
          <div className="card">
            <div className="cardTitle">
              {authUser?.display_name || authUser?.username || t("core.ui.auth.session.current_user_fallback")}
            </div>
            {authUser ? <div className="cardBody">{authUser.username} · {t(`core.ui.auth.role.${authUser.role}`, {}, authUser.role)}</div> : null}
            <div className="cardFooter">
              <button className="chipButton" type="button" onClick={() => requestExit("logout")}>
                {t("core.actions.sign_out")}
              </button>
            </div>
          </div>
        </div>
      ),
    };

    const extensionsEntry: SettingsEntry = {
      kind: "core",
      id: EXTENSIONS_PANEL_ID,
      icon: "puzzle-piece",
      title: t("core.ui.settings.sections.extensions"),
      desc: t("core.ui.settings.sections.extensions_desc"),
      render: () => null,
    };

    const extEntries: SettingsEntry[] = orderedPanels.map((panel) => ({
      kind: "extension",
      id: panel.id,
      icon: panel.icon || "puzzle-piece",
      title: resolveLocalizedString(panel.name),
      desc: panel.description ? resolveLocalizedString(panel.description) : "",
      panel,
    }));
    const primaryExtEntries = extEntries.filter((entry) => entry.id === CAMERAS_PANEL_ID);
    const otherExtEntries = extEntries.filter((entry) => entry.id !== CAMERAS_PANEL_ID);
    const desktop: SettingsEntry[] = isDesktop() ? [{
      kind: "core", id: "__desktop_notifications__", icon: "bell",
      title: locale === "pt-BR" ? "Notificações" : "Notifications", desc: "",
      render: () => <DesktopSettings locale={locale} />,
    }] : [];
    return [compositionsEntry, ...primaryExtEntries, coreEntry, ...desktop, viewEntry, ...otherExtEntries, extensionsEntry];
  }, [
    activeCompositionId,
    backendAvailable,
    canDeleteComposition,
    canManageSpaces,
    canEditComposition,
    firstSpacePending,
    compositionActionId,
    compositionPositions,
    compositionError,
    confirmDeleteCompositionId,
    editingCompositionId,
    editingCompositionName,
    ghostWalls,
    graphicsQuality,
    hasUnsavedChanges,
    locale,
    newCompositionName,
    onActivateComposition,
    onCreateComposition,
    onDeleteComposition,
    onOpenCompositionEditor,
    onOpenPipelines,
    onRenameComposition,
    onSetGhostWalls,
    onSetGraphicsQuality,
    onSetThemeId,
    onSetViewport3dBackground,
    onSetWallHeightPreset,
    onLogout,
    authUser,
    orderedPanels,
    onPatchRenderViewSettings,
    saving,
    installationTimezone,
    timezoneOptions,
    timezoneSaving,
    timezoneError,
    onSetInstallationTimezone,
    renderViewSettings,
    renderViewsWithSettings,
    sortedCompositions,
    t,
    themeId,
    themes,
    viewport3dBackground,
    wallHeightPreset,
    setLocale,
  ]);

  const panelUnavailable = !entries.some(entry => entry.id === activePanelId);
  const activeEntry = useMemo(
    () => entries.find((entry) => entry.id === activePanelId) ?? entries[0],
    [activePanelId, entries],
  );

  useEffect(() => {
    if (activeEntry?.kind !== "extension" || activeEntry.id !== activePanelId ||
        !activeEntry.panel.standalone || !activeEntry.panel.managesOwnPersistence) return;
    // Legacy bookmarks and the last-opened settings panel enter the same collection.
    setActivePanelId(CORE_PANEL_ID);
    try { localStorage.setItem(ACTIVE_PANEL_STORAGE_KEY, CORE_PANEL_ID); } catch { /* storage unavailable */ }
    requestExit(`collection:${activeEntry.id}`);
  }, [activeEntry, activePanelId]);

  const primarySidebarEntries = useMemo(
    () => entries.filter((entry) => PRIMARY_SETTINGS_PANEL_IDS.has(entry.id)),
    [entries],
  );
  const coreEntry = entries.find(entry => entry.id === CORE_PANEL_ID);
  const desktopEntry = entries.find(entry => entry.id === "__desktop_notifications__");
  const viewSidebarEntry = useMemo(
    () => entries.find((entry) => entry.id === VIEW_PANEL_ID) ?? null,
    [entries],
  );
  const extensionManagementSidebarEntry = useMemo(
    () => entries.find((entry) => entry.id === EXTENSIONS_PANEL_ID) ?? null,
    [entries],
  );
  const integrationSidebarEntries = useMemo(
    () =>
      entries.filter(
        (entry) =>
          entry.kind === "extension" &&
          !PRIMARY_SETTINGS_PANEL_IDS.has(entry.id) &&
          entry.id !== EXTENSIONS_PANEL_ID,
      ),
    [entries],
  );

  const unsavedSectionsLabel = useMemo(() => {
    const labels = dirtyExtensionIds
      .map((id) => entries.find((entry) => entry.kind === "extension" && entry.id === id)?.title)
      .filter((value): value is string => Boolean(value));
    return labels.join(", ");
  }, [dirtyExtensionIds, entries]);

  useEffect(() => {
    try {
      localStorage.setItem(ACTIVE_PANEL_STORAGE_KEY, activePanelId);
    } catch {
      // ignore
    }
  }, [activePanelId]);

  useEffect(() => {
    function handleOpenSettingsPanel(event: Event): void {
      const detail = (event as CustomEvent<{ panelId?: unknown }>).detail;
      const panelId = typeof detail?.panelId === "string" ? detail.panelId : "";
      if (!panelId || !entries.some((entry) => entry.id === panelId)) return;
      setActivePanelId(panelId);
    }

    window.addEventListener("toposync:open-settings-panel", handleOpenSettingsPanel);
    return () => window.removeEventListener("toposync:open-settings-panel", handleOpenSettingsPanel);
  }, [entries]);

  useEffect(() => {
    if (lastSettingsRef.current === settings) return;
    lastSettingsRef.current = settings;

    setDraftExtensions((prev) => {
      const next: Record<string, Record<string, unknown>> = { ...prev };
      const current = settings.extensions ?? {};

      for (const [extId, extSettings] of Object.entries(current)) {
        if (dirtyExtensions[extId]) continue;
        next[extId] = extSettings ?? {};
      }

      return next;
    });
  }, [dirtyExtensions, settings]);

  function updateDraftExtensionSettings(extensionId: string, patch: Record<string, unknown>): void {
    setDraftExtensions((prev) => {
      const current = prev[extensionId] ?? {};
      return { ...prev, [extensionId]: { ...current, ...(patch ?? {}) } };
    });
    setDirtyExtensions((prev) => ({ ...prev, [extensionId]: true }));
  }

  function renderExtensionPanel(panel: SettingsPanel): React.ReactNode {
    const extSettings = draftExtensions?.[panel.id] ?? settings.extensions?.[panel.id] ?? {};
    return panel.render({
      i18n,
      api,
      settings: extSettings,
      savedSettings: settings.extensions?.[panel.id],
      saving,
      dirty: Boolean(dirtyExtensions[panel.id]),
      saveRevision: saveRevisions[panel.id] ?? 0,
      saveSettings: async () => { await saveAll(panel.id); },
      discardSettings: () => {
        if (saving) return;
        setDraftExtensions(prev => ({ ...prev, [panel.id]: settings.extensions?.[panel.id] ?? {} }));
        setDirtyExtensions(prev => ({ ...prev, [panel.id]: false }));
        setSaveError(null);
      },
      updateSettings: (patch) => updateDraftExtensionSettings(panel.id, patch ?? {}),
    });
  }

  async function createSettingsComposition(): Promise<void> {
    const name = newCompositionName.trim();
    if (!name || compositionActionId || !backendAvailable) return;
    setCompositionActionId("create");
    setCompositionError(null);
    try {
      const created = await onCreateComposition(name);
      if (!firstSpacePending) setCreatedSpaceId(created.id);
      setNewCompositionName("");
      setEditingCompositionId(null);
      setEditingCompositionName("");
      setConfirmDeleteCompositionId(null);
    } catch (error) {
      if (error instanceof FirstSpaceConflict) setNewCompositionName("");
      setCompositionError(compositionErrorKey(error, "core.compositions.error.create"));
    } finally {
      setCompositionActionId(null);
    }
  }

  async function activateSettingsComposition(compositionId: string): Promise<void> {
    if (compositionActionId || !backendAvailable || compositionId === activeCompositionId) return;
    setCompositionActionId(`activate:${compositionId}`);
    setCompositionError(null);
    try {
      await onActivateComposition(compositionId);
      setConfirmDeleteCompositionId(null);
    } catch (error) {
      setCompositionError(compositionErrorKey(error, "core.compositions.error.activate"));
    } finally {
      setCompositionActionId(null);
    }
  }

  async function renameSettingsComposition(compositionId: string): Promise<void> {
    const name = editingCompositionName.trim();
    if (!name || compositionActionId || !backendAvailable) return;
    setCompositionActionId(`rename:${compositionId}`);
    setCompositionError(null);
    try {
      await onRenameComposition(compositionId, name);
      setEditingCompositionId(null);
      setEditingCompositionName("");
    } catch (error) {
      setCompositionError(compositionErrorKey(error, "core.compositions.error.rename"));
    } finally {
      setCompositionActionId(null);
    }
  }

  async function deleteSettingsComposition(compositionId: string): Promise<void> {
    if (compositionActionId || !backendAvailable || !canDeleteComposition) return;
    setCompositionActionId(`delete:${compositionId}`);
    setCompositionError(null);
    try {
      await onDeleteComposition(compositionId);
      setConfirmDeleteCompositionId(null);
      setEditingCompositionId(null);
      setEditingCompositionName("");
    } catch (error) {
      setCompositionError(compositionErrorKey(error, "core.compositions.error.delete"));
    } finally {
      setCompositionActionId(null);
    }
  }

  async function openSettingsCompositionEditor(compositionId: string): Promise<void> {
    if (compositionActionId || !backendAvailable) return;
    setCompositionActionId(`editor:${compositionId}`);
    setCompositionError(null);
    try {
      if (compositionId !== activeCompositionId) {
        await onActivateComposition(compositionId);
      }
      setCompositionActionId(null);
      onOpenCompositionEditor(pendingCompositionElementId.current, pendingCompositionInitialAction.current,
        pendingTool.current.id, pendingTool.current.resourceId);
      pendingTool.current = {};
      pendingCompositionElementId.current = undefined;
      pendingCompositionInitialAction.current = undefined;
    } catch (error) {
      setCompositionError(compositionErrorKey(error, "core.ui.settings.compositions.error.open_editor"));
      setCompositionActionId(null);
    }
  }

  function requestOpenSettingsCompositionEditor(compositionId: string, elementId?: string, initialAction?: string, toolId?: string, toolResourceId?: string): void {
    if (saving || compositionActionId || !canEditComposition || firstSpacePending) return;
    pendingTool.current = { id: toolId, resourceId: toolResourceId };
    pendingCompositionElementId.current = elementId;
    pendingCompositionInitialAction.current = initialAction;
    if (hasUnsavedChanges) {
      setPendingExitAction("composition_editor");
      setPendingCompositionEditorId(compositionId);
      setConfirmExitOpen(true);
      return;
    }
    void openSettingsCompositionEditor(compositionId);
  }

  useEffect(() => {
    // The session and the busy guard must both reflect the completed POST.
    if (!createdSpaceId || saving || compositionActionId) return;
    setCreatedSpaceId(null);
    if (createdSpaceId !== activeCompositionId) {
      setCompositionError("core.ui.settings.compositions.error.open_editor");
    } else if (canEditComposition) requestOpenSettingsCompositionEditor(createdSpaceId);
    else requestExit("close");
  }, [activeCompositionId, createdSpaceId, saving, compositionActionId, canEditComposition]);

  useEffect(() => {
    function handleOpenCompositionEditor(event: Event): void {
      const detail = (event as CustomEvent<{ compositionId?: unknown; elementId?: unknown; initialAction?: unknown; toolId?: unknown; toolResourceId?: unknown }>).detail;
      const compositionId = typeof detail?.compositionId === "string" ? detail.compositionId : "";
      if (!compositionId || !compositions.some((composition) => composition.id === compositionId)) return;
      requestOpenSettingsCompositionEditor(compositionId,
        typeof detail?.elementId === "string" ? detail.elementId : undefined,
        typeof detail?.initialAction === "string" ? detail.initialAction : undefined,
        typeof detail?.toolId === "string" ? detail.toolId : undefined,
        typeof detail?.toolResourceId === "string" ? detail.toolResourceId : undefined);
    }

    window.addEventListener("toposync:open-composition-editor", handleOpenCompositionEditor);
    return () => window.removeEventListener("toposync:open-composition-editor", handleOpenCompositionEditor);
  });

  async function saveAll(onlyPanel?: string): Promise<boolean> {
    if (!backendAvailable || saving || dirtyExtensionIds.length === 0) return false;
    setSaving(true);
    setSaveError(null);

    for (const extensionId of dirtyExtensionIds) {
      if (onlyPanel && onlyPanel !== extensionId) continue;
      const draft = draftExtensions[extensionId] ?? {};
      try {
        const next = await onPatchExtensionSettings(extensionId, draft);
        setSaveRevisions(prev => ({ ...prev, [extensionId]: (prev[extensionId] ?? 0) + 1 }));
        setDraftExtensions((prev) => ({ ...prev, [extensionId]: next ?? {} }));
        setDirtyExtensions((prev) => ({ ...prev, [extensionId]: false }));
      } catch (err) {
        setSaveError(settingsSaveError(extensionId, err, locale));
        setSaving(false);
        return false;
      }
    }

    setSaving(false);
    return true;
  }

  function discardAll(): void {
    setDraftExtensions(settings.extensions ?? {});
    setDirtyExtensions({});
    setSaveError(null);
  }

  useEffect(() => {
    const panel = new URLSearchParams(search).get("panel");
    if (panel) setActivePanelId(panel);
  }, [search]);

  // Section changes share the same draft. A history transition out of Settings
  // would unmount it before the user could decide what to save.
  const leavingByHistory = useRef(false);
  React.useLayoutEffect(() => {
    if (!hasUnsavedChanges) return;
    const current = window.location.href;
    const state = window.history.state;
    function protectDraft() {
      if (leavingByHistory.current || snapshotPathname().replace(/\/$/, "") === "/settings") return true;
      window.history.pushState(state, "", current);
      if (!saving) {
        setPendingExitAction("history");
        setConfirmExitOpen(true);
      }
      return false;
    }
    function confirmUnload(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    const unguard = guardHistory(protectDraft);
    window.addEventListener("beforeunload", confirmUnload);
    return () => {
      unguard();
      window.removeEventListener("beforeunload", confirmUnload);
    };
  }, [hasUnsavedChanges, saving, search]);

  function selectPanel(id: string): void {
    const panel = panels.find(item => item.id === id && item.standalone && item.managesOwnPersistence);
    if (panel) requestExit(`collection:${id}`);
    else if (id !== activePanelId) {
      setActivePanelId(id);
      replace("/settings?" + new URLSearchParams({ panel: id }));
    }
  }

  function requestExit(action: ExitAction): void {
    if (saving) return;
    if (action !== "composition_editor") setPendingCompositionEditorId(null);
    if (hasUnsavedChanges) {
      setPendingExitAction(action);
      setConfirmExitOpen(true);
      return;
    }
    performExit(action);
  }

  function performExit(action: ExitAction | null): void {
    setConfirmExitOpen(false);
    setPendingExitAction(null);
    setPendingCompositionEditorId(null);
    if (action === "history") {
      leavingByHistory.current = true;
      window.history.back();
    } else if (action?.startsWith("collection:")) onOpenCollection(action.slice("collection:".length));
    else if (action === "pipelines") onOpenPipelines();
    else if (action === "processing_servers") onOpenProcessingServers();
    else if (action === "access") onOpenAccess();
    else if (action === "logout") void onLogout();
    else if (action === "composition_editor" && pendingCompositionEditorId) void openSettingsCompositionEditor(pendingCompositionEditorId);
    else onClose();
  }

  const exitTitle = useMemo(() => {
    if (pendingExitAction?.startsWith("collection:")) return t("core.ui.collection_open_title");
    if (pendingExitAction === "pipelines") return t("core.ui.settings.confirm_open_pipelines_title");
    if (pendingExitAction === "processing_servers") return t("core.ui.settings.confirm_open_processing_servers_title");
    if (pendingExitAction === "access") return t("core.ui.settings.confirm_open_access_title");
    if (pendingExitAction === "logout") return t("core.ui.auth.confirm_sign_out_title");
    if (pendingExitAction === "composition_editor") return t("core.ui.settings.confirm_open_composition_editor_title");
    return t("core.ui.settings.confirm_close_title");
  }, [pendingExitAction, t, locale]);

  const exitDesc = t("core.ui.settings.confirm_discard_continue_desc", {
    suffix: unsavedSectionsLabel ? ` (${unsavedSectionsLabel})` : "",
  });

  const filteredExtensionItems = useMemo(() => {
    const query = extensionQuery.trim().toLowerCase();
    const items = [...(extensionCatalog?.items ?? [])].sort((a, b) => {
      const rank = extensionStatusRank(a.status) - extensionStatusRank(b.status);
      if (rank !== 0) return rank;
      const rec = Number(b.recommended) - Number(a.recommended);
      if (rec !== 0) return rec;
      return a.name.localeCompare(b.name, locale);
    });
    if (!query) return items;
    return items.filter((item) => {
      const haystack = [item.name, item.description, item.extension_id, item.package, item.pip_spec, item.category]
        .join(" ")
        .toLowerCase();
      return haystack.includes(query);
    });
  }, [extensionCatalog, extensionQuery, locale]);

  function extensionStatusLabel(status: ExtensionManagementItem["status"]): string {
    return t(`core.ui.settings.extensions.status.${status}`, {}, status);
  }

  function extensionSourceLabel(source: ExtensionManagementItem["source"]): string {
    return t(`core.ui.settings.extensions.source.${source}`, {}, source);
  }

  function extensionSourceKindLabel(sourceKind: ExtensionManagementItem["source_kind"]): string {
    return t(`core.ui.settings.extensions.source_kind.${sourceKind}`, {}, sourceKind);
  }

  async function runExtensionAction(actionId: string, action: () => Promise<{ ok: boolean; catalog: ExtensionManagementCatalog; error: string | null }>): Promise<void> {
    if (!backendAvailable || extensionActionId) return;
    setExtensionActionId(actionId);
    setExtensionError(null);
    setExtensionNotice(null);
    try {
      const result = await action();
      setExtensionCatalog(result.catalog);
      if (!result.ok) {
        setExtensionError(result.error || t("core.ui.settings.extensions.error.operation_failed"));
      } else {
        setExtensionNotice(t("core.ui.settings.extensions.operation_done"));
      }
    } catch (err) {
      setExtensionError(err instanceof Error ? err.message : String(err));
    } finally {
      setExtensionActionId(null);
    }
  }

  async function submitManualExtension(event: React.FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    const spec = extensionManualSpec.trim();
    if (!spec) return;
    const confirmed = window.confirm(t("core.ui.settings.extensions.confirm_install_manual", { spec }));
    if (!confirmed) return;
    await runExtensionAction("__manual__", async () => {
      const result = await installManualManagedExtension(spec);
      if (result.ok) setExtensionManualSpec("");
      return result;
    });
  }

  function renderSpaceForm() {
    return <SpaceForm first={firstSpacePending} name={newCompositionName} error={compositionError}
      busy={Boolean(compositionActionId) || !backendAvailable}
      onChange={name => { setNewCompositionName(name); setCompositionError(null); }}
      onSubmit={createSettingsComposition} />;
  }

  function renderCompositionsPanel(): React.ReactNode {
    const busy = Boolean(compositionActionId);

    return (
      <div className="settingsPanel compositionsSettingsPanel">
        {!backendAvailable ? (
          <div className="card">
            <div className="cardTitle">{t("core.ui.settings.backend_offline_title")}</div>
            <div className="cardBody">{t("core.ui.settings.backend_offline_desc")}</div>
          </div>
        ) : null}

        {canManageSpaces && <>
          {renderSpaceForm()}
          <div className="sectionDivider" />
        </>}

        <div className="settingsSectionHeader">
          <div>
            <div className="modalSectionTitle">{t("core.compositions.section.list")}</div>
            <div className="settingsDescription">
              {t("core.ui.settings.compositions.list_desc", { count: sortedCompositions.length })}
            </div>
          </div>
        </div>

        {compositionError ? (
          <div className="errorText" role="alert">
            {t(compositionError)}
          </div>
        ) : null}

        <div className="compositionsSettingsList" role="list">
          {sortedCompositions.map((composition) => {
            const isActive = composition.id === activeCompositionId;
            const isEditing = editingCompositionId === composition.id;
            const isConfirmingDelete = confirmDeleteCompositionId === composition.id;
            const rowBusy = compositionActionId?.endsWith(`:${composition.id}`) === true;
            const mainLabel = isConfirmingDelete
              ? t("core.compositions.delete_confirm", { name: composition.name })
              : composition.name;

            if (isEditing) {
              return (
                <div className="compositionsSettingsRow" key={composition.id} role="listitem">
                  <div className="compositionsSettingsEditMain">
                    <input
                      className="input"
                      value={editingCompositionName}
                      onChange={(event) => setEditingCompositionName(event.target.value)}
                      onKeyDown={(event) => {
                        if (event.key === "Enter") void renameSettingsComposition(composition.id);
                        if (event.key === "Escape") {
                          setEditingCompositionId(null);
                          setEditingCompositionName("");
                        }
                      }}
                      disabled={busy || !backendAvailable}
                      autoFocus
                    />
                  </div>
                  <div className="compositionsSettingsActions">
                    <button
                      className="iconButton iconButtonPrimary"
                      type="button"
                      aria-label={t("core.compositions.aria.save_name")}
                      title={t("core.compositions.aria.save_name")}
                      disabled={busy || !backendAvailable || !editingCompositionName.trim()}
                      onClick={() => void renameSettingsComposition(composition.id)}
                    >
                      <Icon name="check" />
                    </button>
                    <button
                      className="iconButton"
                      type="button"
                      aria-label={t("core.compositions.aria.cancel")}
                      title={t("core.compositions.aria.cancel")}
                      disabled={busy}
                      onClick={() => {
                        setEditingCompositionId(null);
                        setEditingCompositionName("");
                      }}
                    >
                      <Icon name="xmark" />
                    </button>
                  </div>
                </div>
              );
            }

            return (
              <div
                className={["compositionsSettingsRow", isActive ? "isActive" : "", isConfirmingDelete ? "isDanger" : ""]
                  .filter(Boolean)
                  .join(" ")}
                key={composition.id}
                role="listitem"
              >
                <button
                  className="compositionsSettingsMain"
                  type="button"
                  disabled={busy || !backendAvailable || !canManageSpaces || isConfirmingDelete || isActive}
                  onClick={() => void activateSettingsComposition(composition.id)}
                  aria-label={
                    isActive
                      ? t("core.ui.settings.compositions.aria.active", { name: composition.name })
                      : t("core.ui.settings.compositions.aria.select", { name: composition.name })
                  }
                >
                  <span className="compositionsSettingsName">{mainLabel}</span>
                  {compositionPositions?.[composition.id] !== undefined && <span className="compositionsSettingsMeta">{t(compositionPositions[composition.id] ? "core.map.positioned" : "core.map.not_positioned")}</span>}
                  <span className="compositionsSettingsMeta">
                    {isActive
                      ? t("core.ui.settings.compositions.active")
                      : t("core.ui.settings.compositions.available")}
                  </span>
                </button>

                <div className="compositionsSettingsActions">
                  {canEditComposition && (isActive || canManageSpaces) && !isConfirmingDelete && <button type="button" className="iconButton" disabled={busy || !backendAvailable} title={t("core.map.position")} aria-label={`${t("core.map.position")}: ${composition.name}`}
                    onClick={() => requestOpenSettingsCompositionEditor(composition.id, undefined, "georeference")}><Icon name="map-location-dot" /></button>}
                  {isConfirmingDelete ? (
                    <>
                      <button
                        className="iconButton"
                        type="button"
                        aria-label={t("core.compositions.aria.cancel_delete")}
                        title={t("core.compositions.aria.cancel_delete")}
                        disabled={busy}
                        onClick={() => setConfirmDeleteCompositionId(null)}
                      >
                        <Icon name="xmark" />
                      </button>
                      <button
                        className="iconButton iconButtonDanger"
                        type="button"
                        aria-label={t("core.compositions.aria.confirm_delete")}
                        title={t("core.compositions.aria.confirm_delete")}
                        disabled={busy || !backendAvailable}
                        onClick={() => void deleteSettingsComposition(composition.id)}
                      >
                        <Icon name="trash" />
                      </button>
                    </>
                  ) : (
                    <>
                      <button
                        className="iconButton iconButtonPrimary"
                        type="button"
                        aria-label={t("core.ui.settings.compositions.aria.open_editor", { name: composition.name })}
                        title={t("core.ui.settings.compositions.open_editor")}
                        disabled={busy || !backendAvailable || !canEditComposition || (!isActive && !canManageSpaces)}
                        onClick={() => requestOpenSettingsCompositionEditor(composition.id)}
                      >
                        <Icon name={rowBusy && compositionActionId?.startsWith("editor:") ? "rotate-right" : "pen-to-square"} />
                      </button>
                      <button
                        className="iconButton"
                        type="button"
                        aria-label={t("core.compositions.aria.rename")}
                        title={t("core.compositions.aria.rename")}
                        disabled={busy || !backendAvailable || !canManageSpaces}
                        onClick={() => {
                          setEditingCompositionId(composition.id);
                          setEditingCompositionName(composition.name);
                          setConfirmDeleteCompositionId(null);
                          setCompositionError(null);
                        }}
                      >
                        <Icon name="i-cursor" />
                      </button>
                      <button
                        className="iconButton iconButtonDanger"
                        type="button"
                        aria-label={t("core.compositions.aria.delete")}
                        title={!canDeleteComposition ? t("core.compositions.cannot_delete_last") : t("core.compositions.aria.delete")}
                        disabled={busy || !backendAvailable || !canDeleteComposition}
                        onClick={() => {
                          if (!canDeleteComposition) return;
                          setConfirmDeleteCompositionId(composition.id);
                          setEditingCompositionId(null);
                          setEditingCompositionName("");
                          setCompositionError(null);
                        }}
                      >
                        <Icon name="trash" />
                      </button>
                    </>
                  )}
                </div>
              </div>
            );
          })}

          {sortedCompositions.length === 0 ? (
            <div className="settingsStatusMuted">{t("core.ui.settings.compositions.empty")}</div>
          ) : null}
        </div>
      </div>
    );
  }

  function renderExtensionActions(item: ExtensionManagementItem): React.ReactNode {
    const busy = extensionActionId === item.extension_id || extensionActionId === `${item.extension_id}:remove`;
    const disabled = !backendAvailable || Boolean(extensionActionId);
    const installAction = item.recommended
      ? () => installRecommendedManagedExtension(item.extension_id)
      : () => installManualManagedExtension(item.pip_spec || item.package);

    return (
      <div className="extensionItemActions">
        {item.status === "not_installed" || item.status === "error" ? (
          item.pip_spec || item.recommended ? (
            <button
              className="primaryButton"
              type="button"
              disabled={disabled || busy}
              onClick={() => {
                const confirmed = window.confirm(
                  t("core.ui.settings.extensions.confirm_install", { name: item.name || item.extension_id }),
                );
                if (!confirmed) return;
                void runExtensionAction(item.extension_id, installAction);
              }}
            >
              <Icon name="download" />
              <span>{busy ? t("core.ui.settings.extensions.installing") : t("core.ui.settings.extensions.install")}</span>
            </button>
          ) : null
        ) : item.enabled ? (
          <button
            className="chipButton"
            type="button"
            disabled={disabled || busy}
            onClick={() => void runExtensionAction(item.extension_id, () => disableManagedExtension(item.extension_id))}
          >
            <Icon name="power-off" />
            <span>{t("core.ui.settings.extensions.disable")}</span>
          </button>
        ) : (
          <button
            className="primaryButton"
            type="button"
            disabled={disabled || busy}
            onClick={() => void runExtensionAction(item.extension_id, () => enableManagedExtension(item.extension_id))}
          >
            <Icon name="power-off" />
            <span>{t("core.ui.settings.extensions.enable")}</span>
          </button>
        )}

        {item.removable ? (
          <button
            className="dangerButton"
            type="button"
            disabled={disabled || busy}
            onClick={() => {
              const confirmed = window.confirm(
                t("core.ui.settings.extensions.confirm_remove", { name: item.name || item.extension_id }),
              );
              if (!confirmed) return;
              void runExtensionAction(`${item.extension_id}:remove`, () => removeManagedExtension(item.extension_id));
            }}
          >
            <Icon name="trash" />
            <span>{t("core.ui.settings.extensions.remove")}</span>
          </button>
        ) : null}
      </div>
    );
  }

  function renderExtensionsManagementPanel(): React.ReactNode {
    const activeCount = extensionCatalog?.items.filter((item) => item.status === "active").length ?? 0;
    const disabledCount = extensionCatalog?.items.filter((item) => item.status === "disabled").length ?? 0;
    const recommendedCount = extensionCatalog?.items.filter((item) => item.recommended).length ?? 0;

    return (
      <div className="extensionsSettingsPanel">
        {!backendAvailable ? (
          <div className="card">
            <div className="cardTitle">{t("core.ui.settings.backend_offline_title")}</div>
            <div className="cardBody">{t("core.ui.settings.backend_offline_desc")}</div>
          </div>
        ) : null}

        {extensionCatalog?.restart_required ? (
          <div className="extensionStatusBanner">
            <Icon name="rotate-right" />
            <div>
              <div className="extensionStatusBannerTitle">{t("core.ui.settings.extensions.restart_required")}</div>
              <div className="extensionStatusBannerDesc">{t("core.ui.settings.extensions.restart_required_desc")}</div>
            </div>
          </div>
        ) : null}

        {extensionError ? <div className="errorText">{extensionError}</div> : null}
        {extensionNotice ? <div className="extensionNotice">{extensionNotice}</div> : null}

        <div className="extensionStatusBanner">
          <Icon name="triangle-exclamation" />
          <div>
            <div className="extensionStatusBannerTitle">{t("core.ui.settings.extensions.trust_title")}</div>
            <div className="extensionStatusBannerDesc">{t("core.ui.settings.extensions.trust_desc")}</div>
          </div>
        </div>

        <div className="extensionSummaryGrid">
          <div className="extensionSummaryItem">
            <span>{t("core.ui.settings.extensions.summary.active")}</span>
            <strong>{activeCount}</strong>
          </div>
          <div className="extensionSummaryItem">
            <span>{t("core.ui.settings.extensions.summary.disabled")}</span>
            <strong>{disabledCount}</strong>
          </div>
          <div className="extensionSummaryItem">
            <span>{t("core.ui.settings.extensions.summary.recommended")}</span>
            <strong>{recommendedCount}</strong>
          </div>
        </div>

        <form className="extensionManualForm" onSubmit={(event) => void submitManualExtension(event)}>
          <label className="field">
            <span className="label">{t("core.ui.settings.extensions.manual_label")}</span>
            <input
              className="input"
              value={extensionManualSpec}
              onChange={(event) => setExtensionManualSpec(event.target.value)}
              placeholder={t("core.ui.settings.extensions.manual_placeholder")}
              disabled={!backendAvailable || Boolean(extensionActionId)}
            />
            <span className="extensionManualHint">{t("core.ui.settings.extensions.manual_hint")}</span>
          </label>
          <button
            className="primaryButton"
            type="submit"
            disabled={!backendAvailable || Boolean(extensionActionId) || !extensionManualSpec.trim()}
          >
            <Icon name="download" />
            <span>{extensionActionId === "__manual__" ? t("core.ui.settings.extensions.installing") : t("core.ui.settings.extensions.install")}</span>
          </button>
        </form>

        <div className="extensionsToolbar">
          <div className="extensionsSearch">
            <Icon name="magnifying-glass" />
            <input
              className="input"
              value={extensionQuery}
              onChange={(event) => setExtensionQuery(event.target.value)}
              placeholder={t("core.ui.settings.extensions.search_placeholder")}
            />
          </div>
          <button className="chipButton" type="button" disabled={!backendAvailable || extensionCatalogLoading} onClick={() => void loadExtensionCatalog()}>
            <Icon name="rotate-right" />
            <span>{t("core.actions.refresh")}</span>
          </button>
        </div>

        {extensionCatalogLoading ? <div className="settingsStatusMuted">{t("core.ui.settings.extensions.loading")}</div> : null}

        <div className="extensionItemsList">
          {filteredExtensionItems.map((item) => (
            <div className="extensionItem" key={item.extension_id}>
              <div className="extensionItemHeader">
                <div className="extensionItemTitleBlock">
                  <div className="extensionItemTitle">{item.name || item.extension_id}</div>
                  {item.description ? <div className="extensionItemDescription">{item.description}</div> : null}
                </div>
                <div className={["extensionStatusBadge", `is-${item.status}`].join(" ")}>
                  {extensionStatusLabel(item.status)}
                </div>
              </div>

              <div className="extensionItemMeta">
                <span>{packageLabel(item)}</span>
                {item.package_version ? <span>{item.package_version}</span> : null}
                <span>{extensionSourceLabel(item.source)}</span>
                <span>{extensionSourceKindLabel(item.source_kind)}</span>
                {item.editable ? <span>{t("core.ui.settings.extensions.editable")}</span> : null}
                {item.category ? <span>{item.category}</span> : null}
              </div>

              {item.status_detail ? <div className="extensionItemDetail">{item.status_detail}</div> : null}
              {item.dependents?.length ? <div className="extensionItemDetail">
                <strong>{t("core.ui.settings.extensions.dependents")}</strong>
                <ul>{item.dependents.map(dependent => <li key={dependent.id}>{dependent.name}</li>)}</ul>
              </div> : null}
              {extensionActivationDiagnostics[item.extension_id] ? (
                <div className="extensionItemDetail">
                  {t("core.ui.settings.extensions.browser_activation_failed", {
                    error: extensionActivationDiagnostics[item.extension_id],
                  })}
                </div>
              ) : null}
              {(item.diagnostics ?? []).slice(0, 3).map((diagnostic) => (
                <div className="extensionItemDetail" key={`${diagnostic.code}:${diagnostic.message}`}>
                  {diagnostic.message || diagnostic.code}
                </div>
              ))}

              <div className="extensionItemFooter">
                <div className="extensionItemBadges">
                  {item.recommended ? <span className="extensionMiniBadge">{t("core.ui.settings.extensions.recommended")}</span> : null}
                  {item.managed ? <span className="extensionMiniBadge">{t("core.ui.settings.extensions.managed")}</span> : null}
                  {item.installed ? <span className="extensionMiniBadge">{t("core.ui.settings.extensions.installed")}</span> : null}
                </div>
                {renderExtensionActions(item)}
              </div>
            </div>
          ))}

          {!extensionCatalogLoading && filteredExtensionItems.length === 0 ? (
            <div className="settingsStatusMuted">{t("core.ui.settings.extensions.no_results")}</div>
          ) : null}
        </div>
      </div>
    );
  }

  function renderSidebarEntry(entry: SettingsEntry): React.ReactNode {
    const selected = entry.id === activePanelId;
    const isDirty = entry.kind === "extension" ? Boolean(dirtyExtensions[entry.id]) : false;
    return (
      <button
        key={entry.id}
        type="button"
        className={["settingsNavItem", selected ? "isSelected" : ""].filter(Boolean).join(" ")}
        onClick={() => { selectPanel(entry.id); }}
      >
        <span className="settingsNavIcon">
          <Icon name={entry.icon} />
        </span>
        <span className="settingsNavText">
          <span className="settingsNavTitleRow">
            <span className="settingsNavTitle">{entry.title}</span>
            {isDirty ? <span className="settingsNavDirtyDot" aria-label={t("core.ui.settings.unsaved_changes")} /> : null}
          </span>
          {entry.desc ? <span className="settingsNavDesc">{entry.desc}</span> : null}
        </span>
      </button>
    );
  }

  function renderSidebarAction(action: ExitAction, icon: string, title: string, desc: string): React.ReactNode {
    return (
      <button key={action} type="button" className="settingsNavItem" onClick={() => requestExit(action)}>
        <span className="settingsNavIcon">
          <Icon name={icon} />
        </span>
        <span className="settingsNavText">
          <span className="settingsNavTitleRow">
            <span className="settingsNavTitle">{title}</span>
          </span>
          <span className="settingsNavDesc">{desc}</span>
        </span>
      </button>
    );
  }

  function renderMobileOption(entry: SettingsEntry): React.ReactNode {
    const dirty = entry.kind === "extension" && dirtyExtensions[entry.id];
    return <option key={entry.id} value={entry.id}>
      {entry.title}{dirty ? ` — ${t("core.ui.settings.unsaved_changes")}` : ""}
    </option>;
  }

  if (firstSpacePending) {
    return <FirstSpacePanel onLogout={authUser ? () => requestExit("logout") : undefined}>
      {renderSpaceForm()}
    </FirstSpacePanel>;
  }

  // A composition is submitted separately from the extension drafts handled by saveAll.
  const showingSpaces = activeEntry?.id === COMPOSITIONS_PANEL_ID;
  const showingCameras = activeEntry.id === CAMERAS_PANEL_ID;
  const cameraSavesInline = showingCameras && new URLSearchParams(search).get("section") === "general" &&
    dirtyExtensionIds.length === 1 && dirtyExtensions[activeEntry.id];
  const hasSpaceDraft = showingSpaces && (newCompositionName.trim() !== "" ||
    (editingCompositionId !== null && editingCompositionName.trim() !== compositions.find(item => item.id === editingCompositionId)?.name));

  return (
    <div className="settingsRoot screenRoot">
      <div className="settingsTopbar">
        <button className="iconButton" type="button" onClick={() => requestExit("close")} aria-label={t("core.actions.back", {}, "Back")}>
          <i className="fa-solid fa-arrow-left" aria-hidden="true" />
        </button>
        <div className="settingsTopbarTitle">{t("core.ui.settings.title")}</div>
        {authUser ? (
          <div className="row" style={{ marginLeft: "auto", gap: 8 }}>
            <span className="settingsStatusMuted">{authUser.display_name || authUser.username}</span>
            <button className="chipButton" type="button" onClick={() => requestExit("logout")}>
              {t("core.actions.sign_out")}
            </button>
          </div>
        ) : null}
      </div>

      <div className="settingsLayout">
        <label className="settingsMobileNavigation">
          <span className="label">{t("core.ui.settings.section")}</span>
          <select className="input" value={activePanelId} onChange={(event) => {
            const value = event.target.value;
            if (value === "__action_pipelines") requestExit("pipelines");
            else if (value === "__action_processing_servers") requestExit("processing_servers");
            else if (value === "__action_access") requestExit("access");
            else selectPanel(value);
          }}>
            <optgroup label={t("core.ui.settings.sidebar.main")}>
              {primarySidebarEntries.map(renderMobileOption)}
              <option value="__action_pipelines">{t("core.ui.settings.nav.pipelines.title")}</option>
              {coreEntry && renderMobileOption(coreEntry)}
            </optgroup>
            <optgroup label={t("core.ui.settings.sidebar.system")}>
              {desktopEntry && renderMobileOption(desktopEntry)}
              {viewSidebarEntry ? renderMobileOption(viewSidebarEntry) : null}
              <option value="__action_processing_servers">{t("core.ui.settings.nav.processing_servers.title")}</option>
              {integrationSidebarEntries.map(renderMobileOption)}
            </optgroup>
            <optgroup label={t("core.ui.settings.sidebar.admin")}>
              {extensionManagementSidebarEntry ? renderMobileOption(extensionManagementSidebarEntry) : null}
              {canManageAccess ? <option value="__action_access">{t("core.ui.settings.nav.access.title")}</option> : null}
            </optgroup>
          </select>
        </label>
        <div className="settingsSidebar">
          <div className="settingsSidebarList">
            <div className="settingsSidebarGroup">
              <div className="settingsSidebarGroupTitle">{t("core.ui.settings.sidebar.main")}</div>
              {primarySidebarEntries.map((entry) => renderSidebarEntry(entry))}
              {renderSidebarAction(
                "pipelines",
                "diagram-project",
                t("core.ui.settings.nav.pipelines.title"),
                t("core.ui.settings.nav.pipelines.desc"),
              )}
              {coreEntry && renderSidebarEntry(coreEntry)}
            </div>

            <div className="settingsSidebarGroup">
              <div className="settingsSidebarGroupTitle">{t("core.ui.settings.sidebar.system")}</div>
              {desktopEntry && renderSidebarEntry(desktopEntry)}
              {viewSidebarEntry ? renderSidebarEntry(viewSidebarEntry) : null}
              {renderSidebarAction(
                "processing_servers",
                "server",
                t("core.ui.settings.nav.processing_servers.title"),
                t("core.ui.settings.nav.processing_servers.desc"),
              )}
              {integrationSidebarEntries.map((entry) => renderSidebarEntry(entry))}
            </div>

            <div className="settingsSidebarGroup">
              <div className="settingsSidebarGroupTitle">{t("core.ui.settings.sidebar.admin")}</div>
              {extensionManagementSidebarEntry ? renderSidebarEntry(extensionManagementSidebarEntry) : null}
              {canManageAccess
                ? renderSidebarAction(
                    "access",
                    "users",
                    t("core.ui.settings.nav.access.title"),
                    t("core.ui.settings.nav.access.desc"),
                  )
                : null}
            </div>
          </div>
        </div>

        <div className="settingsMain">
          {!showingCameras && <div className="settingsHeader">
            <div className="settingsHeaderTitle">{activeEntry.title}</div>
            {activeEntry.desc ? <div className="settingsHeaderDesc">{activeEntry.desc}</div> : null}
          </div>}

          <div className="settingsContent">
            {panelUnavailable && <p role="status">{t("core.ui.settings.panel_unavailable")}</p>}
            {activeEntry.id === EXTENSIONS_PANEL_ID ? (
              renderExtensionsManagementPanel()
            ) : activeEntry.kind === "core" ? (
              activeEntry.render()
            ) : activeEntry.kind === "extension" ? (
              <div key={activeEntry.panel.id}>{renderExtensionPanel(activeEntry.panel)}</div>
            ) : null}
          </div>

          <div className="settingsFooter">
            <div className="settingsFooterStatus">
              {saveError && !confirmExitOpen ? (
                <span className="settingsSaveError" role="alert">{saveError}</span>
              ) : !backendAvailable ? (
                <span className="settingsStatusMuted">{t("core.ui.settings.backend_offline_title")}</span>
              ) : saving ? (
                <span className="settingsStatusMuted">{t("core.ui.settings.saving")}</span>
              ) : hasSpaceDraft && !hasUnsavedChanges ? (
                <span className="settingsStatusMuted">{t("core.ui.settings.unsaved_changes")}</span>
              ) : hasUnsavedChanges ? (
                <span className="settingsStatusMuted">
                  {unsavedSectionsLabel
                    ? t("core.ui.settings.unsaved_changes_in", { sections: unsavedSectionsLabel }, `Unsaved: ${unsavedSectionsLabel}`)
                    : t("core.ui.settings.unsaved_changes")}
                </span>
              ) : (showingSpaces && (compositionError || compositionActionId)) ||
                  (activeEntry?.kind === "extension" && activeEntry.panel.managesOwnPersistence) ? null : (
                <span className="settingsStatusMuted">{t("core.ui.settings.changes_saved")}</span>
              )}
            </div>

            <div className={cameraSavesInline ? "row settingsInlineActions" : "row"} style={{ gap: 10 }}>
              {hasUnsavedChanges ? (
                <>
                  <button className="chipButton" type="button" disabled={saving} onClick={() => setConfirmDiscardOpen(true)}>
                    {t("core.ui.settings.discard_changes")}
                  </button>
                  {!cameraSavesInline && <button className="primaryButton" type="button" disabled={saving || !backendAvailable} onClick={() => void saveAll()}>
                    {saving ? t("core.ui.settings.saving") : t("core.ui.settings.save_all_changes")}
                  </button>}
                </>
              ) : (
                <button className="chipButton" type="button" onClick={() => requestExit("close")}>
                  {t("core.actions.close")}
                </button>
              )}
            </div>
          </div>
        </div>

        {confirmDiscardOpen ? (
          <div className="settingsConfirmBackdrop" role="presentation">
            <div className="settingsConfirmPanel" role="dialog" aria-modal="true" aria-label={t("core.ui.settings.confirm_discard_title")}>
              <div className="settingsConfirmTitle">{t("core.ui.settings.confirm_discard_title")}</div>
              <div className="settingsConfirmDesc">{t("core.ui.settings.confirm_discard_desc")}</div>
              <div className="rowWrap" style={{ justifyContent: "flex-end", marginTop: 14 }}>
                <button className="chipButton" type="button" onClick={() => setConfirmDiscardOpen(false)}>
                  {t("core.actions.cancel")}
                </button>
                <button
                  className="dangerButton"
                  type="button"
                  onClick={() => {
                    discardAll();
                    setConfirmDiscardOpen(false);
                  }}
                >
                  {t("core.ui.settings.discard_changes")}
                </button>
              </div>
            </div>
          </div>
        ) : null}

        {confirmExitOpen ? (
          <div className="settingsConfirmBackdrop" role="presentation">
            <div className="settingsConfirmPanel" role="dialog" aria-modal="true" aria-label={exitTitle}>
              <div className="settingsConfirmTitle">{exitTitle}</div>
              <div className="settingsConfirmDesc">{exitDesc}</div>
              {saveError && <p className="settingsSaveError" role="alert">{saveError}</p>}
              <div className="rowWrap" style={{ justifyContent: "flex-end", marginTop: 14 }}>
                <button className="chipButton" type="button" disabled={saving} onClick={() => {
                  setConfirmExitOpen(false);
                  setPendingExitAction(null);
                  setPendingCompositionEditorId(null);
                  pendingCompositionElementId.current = undefined;
                  pendingCompositionInitialAction.current = undefined;
                  pendingTool.current = {};
                }}>
                  {t("core.ui.settings.continue_editing")}
                </button>
                <button className="dangerButton" type="button" disabled={saving} onClick={() => {
                  discardAll();
                  performExit(pendingExitAction);
                }}>
                  {t("core.ui.settings.discard_changes")}
                </button>
                <button className="primaryButton" type="button" disabled={!backendAvailable || saving} onClick={async () => {
                  if (await saveAll()) performExit(pendingExitAction);
                }}>
                  {t(dirtyExtensionIds.length > 1 ? "core.ui.settings.save_all_changes" : "core.ui.settings.save_changes")}
                </button>
              </div>
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
}
