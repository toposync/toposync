import React, { useEffect, useMemo, useState } from "react";

import type { CompositionElement, CompositionElementPatch, HostI18n, ToposyncHost } from "@toposync/plugin-api";

import { domainFromEntityId, isToggleDomain } from "../domain";
import { readHomeAssistantItemRefs, readRecord, readString } from "../parsing";
import { fetchHomeAssistantRegistry } from "../api/homeAssistantApi";
import { applyHomeAssistantAction, useHomeAssistantLiveStates } from "../liveStates";
import type { HomeAssistantRegistryResponse } from "../types";

type HomeAssistantActionProps = {
  element: CompositionElement;
  update: (patch: CompositionElementPatch) => void;
  close: () => void;
  api: ToposyncHost["api"];
  i18n: HostI18n;
};

export function HomeAssistantAction({
  element,
  close,
  api,
  i18n,
}: HomeAssistantActionProps): React.ReactElement {
  const { t } = i18n.useI18n();
  const props = readRecord(element.props);
  const serverId = readString(props.server_id).trim();
  const items = useMemo(() => readHomeAssistantItemRefs(props.items), [props.items]);
  const [registry, setRegistry] = useState<HomeAssistantRegistryResponse | null>(null);
  const [busyEntityId, setBusyEntityId] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const selectedEntityIds = useMemo(() => {
    const out = new Set<string>();
    for (const item of items) {
      if (item.kind === "entity") out.add(item.id);
      if (item.kind === "device" && registry?.device_entities?.[item.id]) {
        for (const entityId of registry.device_entities[item.id] ?? []) out.add(entityId);
      }
    }
    return [...out];
  }, [items, registry]);

  useEffect(() => {
    if (!serverId) return;
    const hasDevices = items.some((i) => i.kind === "device");
    if (!hasDevices) {
      setRegistry(null);
      return;
    }
    let cancelled = false;
    fetchHomeAssistantRegistry(serverId)
      .then((data) => {
        if (!cancelled) setRegistry(data);
      })
      .catch((e) => {
        if (!cancelled) setErrorMessage(e instanceof Error ? e.message : String(e));
      });
    return () => {
      cancelled = true;
    };
  }, [items, serverId]);

  const states = useHomeAssistantLiveStates(serverId, selectedEntityIds);

  async function toggle(entityId: string) {
    if (!serverId) return;
    setBusyEntityId(entityId);
    setErrorMessage(null);
    try {
      const started = performance.now();
      const res = await api.emitEvent("home_assistant.primary_action_requested", {
        server_id: serverId,
        entity_id: entityId,
      });
      applyHomeAssistantAction(serverId, entityId, res, started);
    } catch (e) {
      setErrorMessage(e instanceof Error ? e.message : String(e));
    } finally {
      setBusyEntityId(null);
    }
  }

  const entityRows = useMemo(() => {
    return selectedEntityIds.map((entityId) => {
      const st = states[entityId] ?? null;
      const state = typeof st?.state === "string" ? st.state : null;
      const domain = domainFromEntityId(entityId);
      const meta = st?.toposync;
      const canToggle = isToggleDomain(domain) && meta?.status === "current";
      const display = meta?.status === "current"
        ? (state === "on" || state === "off" ? t("ext.home_assistant.action." + state) : state)
        : meta?.status === "removed" ? t("ext.home_assistant.action.removed")
        : meta?.last_known_state && meta.age_ms != null
          ? t("ext.home_assistant.action.historical", { seconds: Math.floor(meta.age_ms / 1000), value: meta.last_known_state })
          : t("ext.home_assistant.action.unavailable");
      const label =
        readString(st?.attributes?.friendly_name).trim() ||
        items.find((i) => i.kind === "entity" && i.id === entityId)?.name ||
        entityId;

      return { entityId, label, state: display, canToggle };
    });
  }, [items, selectedEntityIds, states, t]);

  return (
    <div>
      {!serverId ? (
        <div className="card">
          <div className="cardBody">{t("ext.home_assistant.editor.no_servers")}</div>
        </div>
      ) : null}

      {items.length === 0 ? (
        <div className="card">
          <div className="cardBody">{t("ext.home_assistant.action.no_items")}</div>
        </div>
      ) : (
        <div className="choiceList">
          {entityRows.map((row) => (
            <div className="card" key={row.entityId}>
              <div className="cardHeaderRow">
                <div style={{ minWidth: 0 }}>
                  <div className="cardTitle" style={{ marginBottom: 2 }}>
                    {row.label}
                  </div>
                  <div className="cardMeta" role="status" style={{ overflowWrap: "anywhere", minHeight: "3lh" }}>
                    {row.entityId}
                    {row.state ? ` • ${row.state}` : ""}
                  </div>
                </div>
                <button
                  className="iconButton iconButtonPrimary"
                  type="button"
                  disabled={!row.canToggle || busyEntityId !== null}
                  aria-label={t("ext.home_assistant.action.toggle")}
                  onClick={() => toggle(row.entityId)}
                >
                  <i
                    className={["fa-solid", busyEntityId === row.entityId ? "fa-spinner" : "fa-power-off"].join(" ")}
                    aria-hidden="true"
                  />
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {errorMessage ? (
        <>
          <div className="sectionDivider" />
          <div role="alert" className="cardBody" style={{ color: "rgba(252,165,165,0.92)" }}>
            {errorMessage}
          </div>
        </>
      ) : null}

      <div className="sectionDivider" />
      <div className="rowWrap">
        <button className="chipButton" type="button" onClick={close}>
          {t("core.actions.close")}
        </button>
      </div>
    </div>
  );
}
