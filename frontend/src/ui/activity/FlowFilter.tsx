import React, { useEffect, useState } from "react";
import { isAbortError, listPipelines } from "../../util/api";
import { i18n } from "../../util/i18n";
import { Icon } from "../Icon";
import { Modal } from "../Modal";
import "./flowFilter.css";

type FlowOption = { name: string; label: string };
export type FlowSelection = { names: string[]; onChange: (names: string[]) => void };

export function useFlowOptions(enabled: boolean) {
  const [options, setOptions] = useState<FlowOption[]>();
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!enabled || options) return;
    const controller = new AbortController();
    setFailed(false);
    listPipelines({ signal: controller.signal }).then(pipelines => {
      if (controller.signal.aborted) return;
      setOptions(pipelines.map(({ name, display_name }) => ({ name, label: display_name || name }))
        .sort((a, b) => a.label.localeCompare(b.label)));
    }).catch(error => {
      if (!controller.signal.aborted && !isAbortError(error)) setFailed(true);
    });
    return () => controller.abort();
  }, [enabled, attempt, options]);
  return { options, failed, retry: () => setAttempt(n => n + 1) };
}

export function FlowChoices({ names, onChange, catalog }: FlowSelection & { catalog: ReturnType<typeof useFlowOptions> }) {
  const { t } = i18n.useI18n();
  const [search, setSearch] = useState("");
  // Keep the list stationary while checking boxes, then show saved choices first on reopen.
  const [initial] = useState(() => new Set(names));
  const { options, failed, retry } = catalog;
  const term = search.toLowerCase().trim();
  // Older captures can belong to a flow no longer listed in the editor.
  const missing = names.filter(name => !options?.some(option => option.name === name));
  const matches = [...missing.map(name => ({ name, label: name })), ...(options ?? [])]
    .filter(option => (option.name + " " + option.label).toLowerCase().includes(term))
    .sort((a, b) => Number(initial.has(b.name)) - Number(initial.has(a.name)));
  const all = t("core.ui.pipelines.telemetry.aggregate.scope");
  return <>
    <input type="search" aria-label={t("core.metrics.find")} placeholder={t("core.metrics.find")}
      value={search} onChange={event => setSearch(event.target.value)} />
    <div className="flowSelection">
      <label><input type="checkbox" checked={!names.length} disabled={!names.length} onChange={() => onChange([])} />{all}</label>
      <span role="status">{names.length > 0 && t(names.length === 1 ? "core.ui.captures.singleFlow" : "core.metrics.selected", { count: names.length })}</span>
    </div>
    <div className="metricsFilterList">
      {failed ? <p role="alert">{t("core.metrics.flow_error")} <button className="pillButton" type="button" onClick={retry}>
        {t("core.actions.retry")}</button></p> : !options ? <p role="status">{t("core.ui.loading")}</p>
        : !matches.length && <p role="status">{t("core.metrics.no_match")}</p>}
      {matches.map(({ name, label }) => (
        <label key={name}>
          <input type="checkbox" value={name} checked={names.includes(name)}
            onChange={event => onChange(event.target.checked ? [...names, name] : names.filter(item => item !== name))} />
          <span>{label}{name !== label && <small title={name}>{name}</small>}</span>
        </label>
      ))}
    </div>
  </>;
}

export function FlowFilter({ names, onChange }: FlowSelection) {
  const { t } = i18n.useI18n();
  const [draft, setDraft] = useState<string[] | null>(null);
  const catalog = useFlowOptions(draft !== null || names.length === 1);
  const selected = !names.length ? t("core.ui.pipelines.telemetry.aggregate.scope") : names.length === 1
    ? catalog.options?.find(option => option.name === names[0])?.label ?? names[0]
    : t("core.metrics.selected", { count: names.length });
  return <>
    <button type="button" className="pillButton metricsFilter" onClick={() => setDraft(names)}
      aria-haspopup="dialog" title={t("core.metrics.choose")}>
      <Icon name="sliders" /><span>{selected}</span><Icon name="chevron-down" />
    </button>
    <Modal open={draft !== null} title={t("core.metrics.choose")} onClose={() => setDraft(null)}
      panelStyle={{ width: "min(440px, 96vw)" }} bodyClassName="metricsFilterPanel">
      {draft && <>
        <FlowChoices catalog={catalog} names={draft} onChange={setDraft} />
        <button className="pillButton pillButtonPrimary" type="button" onClick={() => { onChange(draft); setDraft(null); }}>
          {t("core.actions.apply")}
        </button>
      </>}
    </Modal>
  </>;
}
