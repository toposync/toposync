import React, { useEffect, useMemo, useState } from "react";
import Select from "react-select";
import CreatableSelect from "react-select/creatable";
import { pipelinesReactSelectStyles, type SelectOption } from "../../../../../frontend/packages/pipeline-ui/select";
import { fetchHomeAssistantServers, fetchHomeAssistantServices, fetchHomeAssistantRegistry } from "../api/homeAssistantApi";

import { configEditor, type PanelProps } from "../../../../../frontend/packages/pipeline-ui/panel";

const loadServers = (_key: string, signal: AbortSignal) => fetchHomeAssistantServers(signal);
const loadNotifyServices = (serverId: string, signal: AbortSignal) => fetchHomeAssistantServices(serverId, "notify", signal);

function useDiscovery<T>(key: string, load: (key: string, signal: AbortSignal) => Promise<T>) {
  const [result, setResult] = useState<{ key: string; value?: T; error?: string }>();
  useEffect(() => {
    setResult(undefined);
    if (!key) return;
    const controller = new AbortController();
    const { signal } = controller;
    void load(key, signal).then(
      value => { if (!signal.aborted) setResult({ key, value }); },
      error => { if (!signal.aborted) setResult({ key, error: String(error instanceof Error ? error.message : error) }); },
    );
    return () => controller.abort();
  }, [key, load]);
  const current = result?.key === key ? result : undefined;
  return { value: current?.value, error: current?.error, loading: Boolean(key && !current) };
}

const HA_BOOLEAN_DEVICE_CLASSES = ["motion", "occupancy", "presence", "opening", "problem", "tamper", ""];

function slugifyHomeAssistantEntityKey(value: string): string {
  const normalized = String(value || "")
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9_]+/g, "_")
    .replace(/_+/g, "_")
    .replace(/^_+|_+$/g, "");
  if (!normalized) return "";
  return /^[0-9]/.test(normalized) ? `s_${normalized}` : normalized.slice(0, 80);
}

export function HomeAssistantBooleanStateConfigCard(props: PanelProps): React.ReactElement {
  const { config, showAdvanced, i18n } = props;
  const onUpdateConfig = configEditor(props);
  const { t } = i18n.useI18n();
  const { value: servers, loading: loadingServers, error: serversError } = useDiscovery("servers", loadServers);

  const serverId = String(config.server_id ?? "").trim();
  const targetModeRaw = String(config.target_mode ?? "managed_state").trim();
  const targetMode = targetModeRaw === "existing_input_boolean" ? "existing_input_boolean" : "managed_state";
  const managedName = String(config.managed_name ?? "");
  const managedEntityKey = String(config.managed_entity_key ?? "").trim();
  const managedEntityKeyPreview = managedEntityKey || slugifyHomeAssistantEntityKey(managedName);
  const managedEntityPreview = managedEntityKeyPreview ? `binary_sensor.toposync_${managedEntityKeyPreview}` : "";
  const deviceClassRaw = String(config.device_class ?? "motion").trim();
  const deviceClass = HA_BOOLEAN_DEVICE_CLASSES.includes(deviceClassRaw) ? deviceClassRaw : "motion";
  const existingEntityId = String(config.existing_entity_id ?? "").trim();
  const booleanPath = String(config.boolean_path ?? "");
  const shutdownBehaviorRaw = String(config.shutdown_behavior ?? "off").trim();
  const shutdownBehavior = ["off", "unavailable", "keep"].includes(shutdownBehaviorRaw) ? shutdownBehaviorRaw : "off";

  const { value: registry, loading: loadingRegistry, error: registryError } =
    useDiscovery(targetMode === "existing_input_boolean" ? serverId : "", fetchHomeAssistantRegistry);

  const serverOptions = useMemo(
    () =>
      (servers ?? [])
        .map((server) => {
          const id = String(server.id || "").trim();
          if (!id) return null;
          const name = String(server.name || "").trim();
          const host = String(server.host || "").trim();
          return { value: id, label: name ? `${name} (${host || id})` : host || id };
        })
        .filter((option): option is SelectOption => Boolean(option))
        .sort((a, b) => a.label.localeCompare(b.label)),
    [servers],
  );

  const inputBooleanOptions = useMemo(
    () =>
      (registry?.entities ?? [])
        .map((entity) => {
          const entityId = String(entity.entity_id || "").trim();
          const domain = String(entity.domain || entityId.split(".", 1)[0] || "").trim();
          if (!entityId || domain !== "input_boolean") return null;
          const name = String(entity.name || "").trim();
          return { value: entityId, label: name && name !== entityId ? `${name} (${entityId})` : entityId };
        })
        .filter((option): option is SelectOption => Boolean(option))
        .sort((a, b) => a.label.localeCompare(b.label)),
    [registry],
  );

  const selectedInputBoolean = existingEntityId
    ? inputBooleanOptions.find((option) => option.value === existingEntityId) ?? { value: existingEntityId, label: existingEntityId }
    : null;

  const deviceClassOptions = useMemo(
    () =>
      HA_BOOLEAN_DEVICE_CLASSES.map((value) => ({
        value,
        label: t(`core.ui.pipelines.panels.home_assistant_boolean_state.device_class.${value || "none"}`),
      })),
    [t],
  );

  useEffect(() => {
    if (serverId || serverOptions.length === 0) return;
    const preferredServer = serverOptions[0] ?? null;
    if (!preferredServer) return;
    onUpdateConfig((prev) => {
      const currentServerId = String(prev.server_id ?? "").trim();
      if (currentServerId) return prev;
      return { ...prev, server_id: preferredServer.value };
    });
  }, [onUpdateConfig, serverId, serverOptions]);

  useEffect(() => {
    if (targetMode !== "managed_state" || managedEntityKey || !managedName.trim()) return;
    const nextKey = slugifyHomeAssistantEntityKey(managedName);
    if (!nextKey) return;
    onUpdateConfig((prev) => {
      const currentKey = String(prev.managed_entity_key ?? "").trim();
      if (currentKey) return prev;
      return { ...prev, managed_entity_key: nextKey };
    });
  }, [managedEntityKey, managedName, onUpdateConfig, targetMode]);

  return (
    <div className="pipelinesOperatorConfigCard">
      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.home_assistant_boolean_state.server")}</span>
        <select
          className="pipelinesSelect"
          value={serverId}
          onChange={(event) => {
            const nextServerId = String(event.target.value || "").trim();
            onUpdateConfig((prev) => ({
              ...prev,
              server_id: nextServerId,
              existing_entity_id: nextServerId === serverId ? String(prev.existing_entity_id ?? "") : "",
            }));
          }}
        >
          <option value="">{t("core.ui.pipelines.panels.home_assistant_boolean_state.server_placeholder")}</option>
          {serverOptions.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>
      {loadingServers ? (
        <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_boolean_state.server_loading")}</div>
      ) : serversError ? (
        <div className="pipelinesInlineError">
          {t("core.ui.pipelines.panels.home_assistant_boolean_state.server_load_failed", { error: serversError })}
        </div>
      ) : !servers?.length ? (
        <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_boolean_state.server_empty")}</div>
      ) : null}

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.home_assistant_boolean_state.target_mode")}</span>
        <select
          className="pipelinesSelect"
          value={targetMode}
          onChange={(event) => {
            const nextMode = String(event.target.value || "managed_state").trim();
            onUpdateConfig((prev) => ({
              ...prev,
              target_mode: nextMode === "existing_input_boolean" ? "existing_input_boolean" : "managed_state",
            }));
          }}
        >
          <option value="managed_state">{t("core.ui.pipelines.panels.home_assistant_boolean_state.target_mode.managed_state")}</option>
          <option value="existing_input_boolean">
            {t("core.ui.pipelines.panels.home_assistant_boolean_state.target_mode.existing_input_boolean")}
          </option>
        </select>
      </label>

      {targetMode === "managed_state" ? (
        <>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.home_assistant_boolean_state.managed_name")}</span>
            <input
              className="pipelinesInput"
              type="text"
              value={managedName}
              placeholder={t("core.ui.pipelines.panels.home_assistant_boolean_state.managed_name_placeholder")}
              onChange={(event) => {
                const nextName = String(event.target.value ?? "");
                onUpdateConfig((prev) => {
                  const currentKey = String(prev.managed_entity_key ?? "").trim();
                  const next: Record<string, unknown> = { ...prev, managed_name: nextName };
                  if (!currentKey) {
                    const nextKey = slugifyHomeAssistantEntityKey(nextName);
                    if (nextKey) next.managed_entity_key = nextKey;
                  }
                  return next;
                });
              }}
            />
          </label>
          {managedEntityPreview ? (
            <div className="pipelinesStepHint">
              {t("core.ui.pipelines.panels.home_assistant_boolean_state.managed_entity_preview", { entity_id: managedEntityPreview })}
            </div>
          ) : (
            <div className="pipelinesInlineError">{t("core.ui.pipelines.panels.home_assistant_boolean_state.managed_name_required")}</div>
          )}

          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.home_assistant_boolean_state.device_class")}</span>
            <select
              className="pipelinesSelect"
              value={deviceClass}
              onChange={(event) => {
                const nextValue = String(event.target.value || "").trim();
                onUpdateConfig((prev) => ({ ...prev, device_class: HA_BOOLEAN_DEVICE_CLASSES.includes(nextValue) ? nextValue : "motion" }));
              }}
            >
              {deviceClassOptions.map((option) => (
                <option key={option.value || "none"} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
        </>
      ) : (
        <>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.home_assistant_boolean_state.existing_entity")}</span>
            <Select<SelectOption, false>
              noOptionsMessage={() => t("core.ui.pipelines.select.no_options")}
              loadingMessage={() => t("core.ui.pipelines.select.loading")}
              styles={pipelinesReactSelectStyles}
              options={inputBooleanOptions}
              value={selectedInputBoolean}
              isClearable
              isDisabled={!serverId}
              placeholder={t("core.ui.pipelines.panels.home_assistant_boolean_state.existing_entity_placeholder")}
              onChange={(value) => {
                onUpdateConfig((prev) => ({ ...prev, existing_entity_id: String(value?.value || "").trim() }));
              }}
            />
          </label>
          {!serverId ? (
            <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_boolean_state.existing_select_server_first")}</div>
          ) : loadingRegistry ? (
            <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_boolean_state.existing_loading")}</div>
          ) : registryError ? (
            <div className="pipelinesInlineError">
              {t("core.ui.pipelines.panels.home_assistant_boolean_state.existing_load_failed", { error: registryError })}
            </div>
          ) : inputBooleanOptions.length === 0 ? (
            <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_boolean_state.existing_empty")}</div>
          ) : !existingEntityId ? (
            <div className="pipelinesInlineError">{t("core.ui.pipelines.panels.home_assistant_boolean_state.existing_required")}</div>
          ) : null}
        </>
      )}

      {showAdvanced ? (
        <>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.home_assistant_boolean_state.boolean_path")}</span>
            <input
              className="pipelinesInput"
              type="text"
              value={booleanPath}
              placeholder={t("core.ui.pipelines.panels.home_assistant_boolean_state.boolean_path_placeholder")}
              onChange={(event) => {
                onUpdateConfig((prev) => ({ ...prev, boolean_path: String(event.target.value ?? "") }));
              }}
            />
          </label>

          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.home_assistant_boolean_state.shutdown_behavior")}</span>
            <select
              className="pipelinesSelect"
              value={shutdownBehavior}
              onChange={(event) => {
                const nextValue = String(event.target.value || "off").trim();
                onUpdateConfig((prev) => ({ ...prev, shutdown_behavior: ["off", "unavailable", "keep"].includes(nextValue) ? nextValue : "off" }));
              }}
            >
              <option value="off">{t("core.ui.pipelines.panels.home_assistant_boolean_state.shutdown_behavior.off")}</option>
              <option value="unavailable">{t("core.ui.pipelines.panels.home_assistant_boolean_state.shutdown_behavior.unavailable")}</option>
              <option value="keep">{t("core.ui.pipelines.panels.home_assistant_boolean_state.shutdown_behavior.keep")}</option>
            </select>
          </label>
        </>
      ) : null}
    </div>
  );
}

export function HomeAssistantNotifyConfigCard(props: PanelProps): React.ReactElement {
  const { config, showAdvanced, i18n } = props;
  const onUpdateConfig = configEditor(props);
  const { t } = i18n.useI18n();
  const { value: servers, loading: loadingServers, error: serversError } = useDiscovery("servers", loadServers);

  const serverId = String(config.server_id ?? "").trim();
  const notifyService = String(config.notify_service ?? "").trim();
  const notifyWhenRaw = String(config.notify_when ?? "open").trim().toLowerCase();
  const notifyWhen = ["open", "open_update", "close", "all"].includes(notifyWhenRaw) ? notifyWhenRaw : "open";
  const closeBehaviorRaw = String(config.close_behavior ?? "ignore").trim().toLowerCase();
  const title = String(config.title ?? "");
  const message = String(config.message ?? "");
  const tagTemplate = String(config.tag_template ?? "");

  useEffect(() => {
    if (notifyWhen !== "open" && notifyWhen !== "open_update") return;
    if (closeBehaviorRaw === "ignore") return;
    onUpdateConfig((prev) => ({ ...prev, close_behavior: "ignore" }));
  }, [closeBehaviorRaw, notifyWhen, onUpdateConfig]);

  const { value: notifyServices, loading: loadingNotifyServices, error: notifyServicesError } =
    useDiscovery(serverId, loadNotifyServices);

  const serverOptions = useMemo(
    () =>
      (servers ?? [])
        .map((server) => {
          const id = String(server.id || "").trim();
          if (!id) return null;
          const name = String(server.name || "").trim();
          const host = String(server.host || "").trim();
          return { value: id, label: name ? `${name} (${host || id})` : host || id };
        })
        .filter((option): option is SelectOption => Boolean(option))
        .sort((a, b) => a.label.localeCompare(b.label)),
    [servers],
  );

  const notifyServiceOptions = useMemo(
    () =>
      (notifyServices ?? [])
        .map((item) => {
          const domain = String(item.domain || "").trim();
          const service = String(item.service || "").trim();
          if (!domain || !service) return null;
          const fullService = `${domain}.${service}`;
          const name = String(item.name || "").trim();
          return {
            value: fullService,
            label: name ? `${name} (${fullService})` : fullService,
          };
        })
        .filter((option): option is SelectOption => Boolean(option))
        .sort((a, b) => a.label.localeCompare(b.label)),
    [notifyServices],
  );

  const selectedNotifyServiceOption = notifyService
    ? notifyServiceOptions.find((option) => option.value === notifyService) ?? { value: notifyService, label: notifyService }
    : null;

  useEffect(() => {
    if (serverId || serverOptions.length === 0) return;
    const preferredServer = serverOptions[0] ?? null;
    if (!preferredServer) return;
    onUpdateConfig((prev) => {
      const currentServerId = String(prev.server_id ?? "").trim();
      if (currentServerId) return prev;
      return { ...prev, server_id: preferredServer.value };
    });
  }, [onUpdateConfig, serverId, serverOptions]);

  useEffect(() => {
    if (!serverId || notifyService || notifyServiceOptions.length === 0) return;
    const preferredOption =
      notifyServiceOptions.find((option) => option.value.startsWith("notify.mobile_app_")) ?? notifyServiceOptions[0] ?? null;
    if (!preferredOption) return;
    onUpdateConfig((prev) => {
      const currentValue = String(prev.notify_service ?? "").trim();
      if (currentValue) return prev;
      return { ...prev, notify_service: preferredOption.value };
    });
  }, [notifyService, notifyServiceOptions, onUpdateConfig, serverId]);

  return (
    <div className="pipelinesOperatorConfigCard">
      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.home_assistant_notify.server")}</span>
        <select
          className="pipelinesSelect"
          value={serverId}
          onChange={(event) => {
            const nextServerId = String(event.target.value || "").trim();
            onUpdateConfig((prev) => ({
              ...prev,
              server_id: nextServerId,
              notify_service: nextServerId === serverId ? String(prev.notify_service ?? "") : "",
            }));
          }}
        >
          <option value="">{t("core.ui.pipelines.panels.home_assistant_notify.server_placeholder")}</option>
          {serverOptions.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>
      {loadingServers ? (
        <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_notify.server_loading")}</div>
      ) : serversError ? (
        <div className="pipelinesInlineError">
          {t("core.ui.pipelines.panels.home_assistant_notify.server_load_failed", { error: serversError })}
        </div>
      ) : !servers?.length ? (
        <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_notify.server_empty")}</div>
      ) : (
        <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_notify.server_hint")}</div>
      )}

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.home_assistant_notify.target")}</span>
        <CreatableSelect<SelectOption, false>
          formatCreateLabel={(value) => t("core.ui.pipelines.select.create", { value })}
          noOptionsMessage={() => t("core.ui.pipelines.select.no_options")}
          loadingMessage={() => t("core.ui.pipelines.select.loading")}
          styles={pipelinesReactSelectStyles}
          options={notifyServiceOptions}
          value={selectedNotifyServiceOption}
          isClearable
          isDisabled={!serverId}
          placeholder={t("core.ui.pipelines.panels.home_assistant_notify.target_placeholder")}
          onChange={(value) => {
            onUpdateConfig((prev) => ({ ...prev, notify_service: String(value?.value || "").trim() }));
          }}
        />
      </label>
      {!serverId ? (
        <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_notify.target_select_server_first")}</div>
      ) : loadingNotifyServices ? (
        <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_notify.target_loading")}</div>
      ) : notifyServicesError ? (
        <div className="pipelinesInlineError">
          {t("core.ui.pipelines.panels.home_assistant_notify.target_load_failed", { error: notifyServicesError })}
        </div>
      ) : notifyServiceOptions.length === 0 ? (
        <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_notify.target_empty")}</div>
      ) : !notifyService ? (
        <div className="pipelinesInlineError">{t("core.ui.pipelines.panels.home_assistant_notify.target_required")}</div>
      ) : (
        <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_notify.target_hint")}</div>
      )}

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.home_assistant_notify.notify_when")}</span>
        <select
          className="pipelinesSelect"
          value={notifyWhen}
          onChange={(event) => {
            const nextValue = String(event.target.value || "open").trim().toLowerCase();
            onUpdateConfig((prev) => ({
              ...prev,
              notify_when: ["open", "open_update", "close", "all"].includes(nextValue) ? nextValue : "open",
            }));
          }}
        >
          <option value="open">{t("core.ui.pipelines.panels.home_assistant_notify.notify_when.open")}</option>
          <option value="open_update">{t("core.ui.pipelines.panels.home_assistant_notify.notify_when.open_update")}</option>
          <option value="close">{t("core.ui.pipelines.panels.home_assistant_notify.notify_when.close")}</option>
          <option value="all">{t("core.ui.pipelines.panels.home_assistant_notify.notify_when.all")}</option>
        </select>
      </label>
      <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_notify.notify_when_hint")}</div>

      {notifyWhen === "open" || notifyWhen === "open_update" ? (
        <>
          <div className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.home_assistant_notify.close_behavior")}</span>
          </div>
          <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_notify.close_behavior.fixed_ignore")}</div>
          <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_notify.close_behavior_hint")}</div>
        </>
      ) : null}

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.home_assistant_notify.title")}</span>
        <input
          className="pipelinesInput"
          type="text"
          value={title}
          placeholder={t("core.ui.pipelines.panels.home_assistant_notify.title_placeholder")}
          onChange={(event) => {
            const nextValue = String(event.target.value ?? "");
            onUpdateConfig((prev) => ({ ...prev, title: nextValue }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.home_assistant_notify.message")}</span>
        <input
          className="pipelinesInput"
          type="text"
          value={message}
          placeholder={t("core.ui.pipelines.panels.home_assistant_notify.message_placeholder")}
          onChange={(event) => {
            const nextValue = String(event.target.value ?? "");
            onUpdateConfig((prev) => ({ ...prev, message: nextValue }));
          }}
        />
      </label>
      <div className="pipelinesStepHint">
        {t("core.ui.pipelines.panels.home_assistant_notify.template_hint_prefix")} <code>{"{{camera_name}}"}</code>,{" "}
        <code>{"{{subject.category}}"}</code>, <code>{"{{area_label}}"}</code>, <code>{"{{payload.some_field}}"}</code>.
      </div>

      {showAdvanced ? (
        <>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.home_assistant_notify.tag_template")}</span>
            <input
              className="pipelinesInput"
              type="text"
              value={tagTemplate}
              placeholder={t("core.ui.pipelines.panels.home_assistant_notify.tag_template_placeholder")}
              onChange={(event) => {
                const nextValue = String(event.target.value ?? "");
                onUpdateConfig((prev) => ({ ...prev, tag_template: nextValue }));
              }}
            />
          </label>
          <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_notify.tag_template_hint")}</div>
          {!tagTemplate ? <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.home_assistant_notify.tag_template_blank_hint")}</div> : null}
        </>
      ) : null}
    </div>
  );
}
