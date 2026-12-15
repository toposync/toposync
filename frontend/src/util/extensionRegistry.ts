import type {
  EditorTool, ElementEditorPanel, ElementType, FileDropHandler, NotificationDetailPanel,
  NotificationHistoryAssistant, NotificationHistoryFilter, NotificationRenderer,
  PipelineOperatorPanel, PipelineReviewPanel, RenderViewDefinition, SettingsPanel,
  ThemeDefinition, ToposyncHost, TranslationBundle,
} from "@toposync/plugin-api";

import type { ActivateExtension } from "./moduleFederation";

export type ExtensionServices = Pick<ToposyncHost, "api" | "i18n" | "ui">;

type Contributions = {
  elementTypesById: ElementType;
  elementEditorPanels: ElementEditorPanel;
  notificationRenderersById: NotificationRenderer;
  notificationHistoryFilters: NotificationHistoryFilter;
  historyAssistants: NotificationHistoryAssistant;
  notificationDetailPanelsById: NotificationDetailPanel;
  editorToolsById: EditorTool;
  fileDropHandlersById: FileDropHandler;
  settingsPanelsById: SettingsPanel;
  pipelineReviewPanels: PipelineReviewPanel;
  pipelineOperatorPanelsByOperatorId: PipelineOperatorPanel;
  renderViewsById: RenderViewDefinition;
  themesById: ThemeDefinition;
};

type Registry = { [K in keyof Contributions]: Record<string, Contributions[K]> };

function validKey(value: string): boolean {
  return typeof value === "string" && value.trim() !== "" && !Object.hasOwn(Object.prototype, value);
}

export function createExtensionRegistry(builtin: ElementType) {
  const listeners = new Set<() => void>();
  let current: Registry = {
    elementTypesById: { [builtin.type]: builtin },
    elementEditorPanels: {}, notificationRenderersById: {}, notificationHistoryFilters: {},
    historyAssistants: {}, notificationDetailPanelsById: {}, editorToolsById: {},
    fileDropHandlersById: {}, settingsPanelsById: {}, pipelineReviewPanels: {},
    pipelineOperatorPanelsByOperatorId: {}, renderViewsById: {}, themesById: {},
  };

  async function activate(activateExtension: ActivateExtension, services: ExtensionServices, signal: AbortSignal) {
    const registrations: Array<(draft: Registry) => void> = [];
    const translations: TranslationBundle = {};
    let phase: "registering" | "active" | "failed" = "registering";

    function stage<K extends keyof Contributions>(kind: K, id: string, item: Contributions[K]) {
      if (phase !== "registering" || signal.aborted) return;
      if (!validKey(id)) throw new Error("invalid_registration");
      const contribution = { ...item };
      registrations.push(draft => {
        if (Object.hasOwn(draft[kind], id)) throw new Error("duplicate_registration");
        draft[kind] = { ...draft[kind], [id]: contribution };
      });
    }

    function registerTranslations(bundle: TranslationBundle) {
      if (phase !== "registering" || signal.aborted) return;
      for (const locale of ["en", "pt-BR"] as const) {
        const entries = bundle[locale];
        if (!entries) continue;
        const dictionary = translations[locale] ??= {};
        for (const [key, value] of Object.entries(entries)) {
          if (!validKey(key) || typeof value !== "string") throw new Error("invalid_translation");
          dictionary[key] = value;
        }
      }
    }

    // Factories may retain a service during registration. Calls are only valid after publication.
    function whenActive<T extends object>(service: T): T {
      const facade = { ...service };
      for (const key of Object.keys(facade) as (keyof T)[]) {
        const method = facade[key];
        if (typeof method !== "function") continue;
        facade[key] = new Proxy(method, {
          apply(target, receiver, args) {
            if (phase !== "active" || signal.aborted) throw new Error("extension_not_active");
            return Reflect.apply(target, receiver, args);
          },
        });
      }
      return facade;
    }

    const i18n = whenActive(services.i18n);
    const host: ToposyncHost = {
      registerElementType: item => stage("elementTypesById", item.type, item),
      registerElementEditorPanel: item => stage("elementEditorPanels", item.id, item),
      registerNotificationRenderer: item => stage("notificationRenderersById", item.id, item),
      registerNotificationHistoryFilter: item => stage("notificationHistoryFilters", item.id, item),
      registerNotificationHistoryAssistant: item => stage("historyAssistants", item.id, item),
      registerNotificationDetailPanel: item => stage("notificationDetailPanelsById", item.id, item),
      registerEditorTool: item => stage("editorToolsById", item.id, item),
      registerFileDropHandler: item => stage("fileDropHandlersById", item.id, item),
      registerSettingsPanel: item => stage("settingsPanelsById", item.id, item),
      registerPipelineReviewPanel: item => stage("pipelineReviewPanels", item.id, item),
      registerPipelineOperatorPanel: item => stage("pipelineOperatorPanelsByOperatorId", item.operatorId, item),
      registerRenderView: item => stage("renderViewsById", item.id, item),
      registerTheme: item => stage("themesById", item.id, item),
      api: whenActive(services.api),
      ui: whenActive(services.ui),
      i18n: {
        t: services.i18n.t,
        getLocale: services.i18n.getLocale,
        registerTranslations,
        setLocale: locale => i18n.setLocale(locale),
        subscribe: listener => i18n.subscribe(() => {
          try { listener(); } catch { console.warn("extension_translation_listener_failed"); }
        }),
        useI18n: () => i18n.useI18n(),
      },
    };

    try {
      await activateExtension(host);
      if (signal.aborted) throw new Error("activation_cancelled");
      // Start from the latest snapshot. Another independent activation may have finished first.
      const next = { ...current };
      for (const register of registrations) register(next);
      services.i18n.registerTranslations(translations);
      current = next;
      phase = "active";
    } catch (error) {
      phase = "failed";
      throw error;
    } finally {
      registrations.length = 0;
    }
    for (const listener of listeners) listener();
  }

  return {
    activate,
    getSnapshot: () => current,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}

export type ExtensionRegistry = ReturnType<typeof createExtensionRegistry>;
