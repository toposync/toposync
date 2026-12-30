import React, { useEffect, useMemo, useState } from "react";

import type { CompositionElement, CompositionElementPatch, HostI18n, ToposyncHost } from "@toposync/plugin-api";

import { useRepeatedPress } from "../../../../../frontend/shared/useRepeatedPress";
import { readHomeAssistantItemRefs, readRecord, readString } from "../parsing";
import { fetchHomeAssistantRegistry } from "../api/homeAssistantApi";
import { boolStateForDomain, domainFromEntityId, requiresExplicitAction } from "../domain";
import {
  canToggleHomeAssistantEntity,
  homeAssistantActionStatus,
  toggleHomeAssistantEntity,
  useHomeAssistantLiveStates,
} from "../liveStates";
import type { HomeAssistantRegistryResponse } from "../types";

const deviceStates = new Set(["open", "closed", "opening", "closing", "locked", "unlocked", "locking", "unlocking", "jammed"]);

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
  const repeatedPress = useRepeatedPress();
  const props = readRecord(element.props);
  const serverId = readString(props.server_id).trim();
  const items = useMemo(() => readHomeAssistantItemRefs(props.items), [props.items]);
  const [registry, setRegistry] = useState<HomeAssistantRegistryResponse | null>(null);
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

  const entityRows = useMemo(() => {
    return selectedEntityIds.map((entityId) => {
      const st = states[entityId] ?? null;
      const state = typeof st?.state === "string" ? st.state : null;
      const meta = st?.toposync;
      const action = homeAssistantActionStatus(serverId, entityId);
      const canToggle = canToggleHomeAssistantEntity(serverId, entityId);
      const domain = domainFromEntityId(entityId);
      const explicit = requiresExplicitAction(domain);
      const unstable = explicit && meta?.status === "current" && boolStateForDomain(domain, state ?? "") === null;
      const moving = unstable &&
        (state === "opening" || state === "closing" || state === "locking" || state === "unlocking");
      const translateState = state === "on" || state === "off" || (explicit && state && deviceStates.has(state));
      const display = meta?.status === "current"
        ? (translateState ? t("ext.home_assistant.action." + state) : state)
        : meta?.status === "removed" ? t("ext.home_assistant.action.removed")
        : meta?.last_known_state && meta.age_ms != null
          ? t("ext.home_assistant.action.historical", { seconds: Math.floor(meta.age_ms / 1000), value: meta.last_known_state })
          : t("ext.home_assistant.action.unavailable");
      const label =
        readString(st?.attributes?.friendly_name).trim() ||
        items.find((i) => i.kind === "entity" && i.id === entityId)?.name ||
        entityId;

      const feedback = unstable ? display : action === "pending" ? t("ext.home_assistant.action.pending")
        : action === "checking" && meta?.status === "current" ? t("ext.home_assistant.action.checking") : display;
      return { entityId, label, state: feedback, canToggle, action, moving, displayedState: state ?? undefined };
    });
  }, [items, selectedEntityIds, serverId, states, t]);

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
                  {row.action && row.action !== "pending" && (!row.moving || row.action === "denied") ? (
                    <div role="alert">{t(row.action === "denied" ? "ext.home_assistant.action.denied" : "ext.home_assistant.action.unconfirmed")}</div>
                  ) : null}
                </div>
                <button
                  className="iconButton iconButtonPrimary"
                  type="button"
                  disabled={!row.canToggle}
                  aria-busy={row.action === "pending" || row.moving}
                  aria-label={t("ext.home_assistant.action.toggle")}
                  onClick={event => {
                    if (!repeatedPress(event)) void toggleHomeAssistantEntity(api, serverId, row.entityId, row.displayedState);
                  }}
                >
                  <i
                    className={["fa-solid", row.action === "pending" ? "fa-spinner fa-spin" : "fa-power-off"].join(" ")}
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
