import React, { useEffect, useMemo, useState } from "react";
import { isAbortError, listPipelineOperators, listPipelines, type PipelineOperatorDefinition } from "../../../util/api";
import { i18n } from "../../../util/i18n";
import type { NotificationTimeRange } from "../../../util/notificationPeriod";
import { Icon } from "../../Icon";
import { Modal } from "../../Modal";
import { MetricsTimeline, type MetricsReadingState } from "./MetricsTimeline";
import { buildTelemetryMetricTargets } from "./telemetryMetrics";

export type { MetricsReadingState } from "./MetricsTimeline";

type FlowOption = { name: string; label: string };
const ALL_FLOWS: string[] = [];

type Props = {
  timeRange?: NotificationTimeRange;
  live: boolean;
  onApplyRange: (startSeconds: number, endSeconds: number) => void;
  initialPipeline?: string;
  readingState?: MetricsReadingState;
  onOpenNotification?: (id: string) => void;
  activeNotificationId?: string | null;
};

function FlowFilter({ options, value, onChange }: {
  options: FlowOption[];
  value: string[];
  onChange: (names: string[]) => void;
}) {
  const { t } = i18n.useI18n();
  const [draft, setDraft] = useState<string[] | null>(null);
  const [search, setSearch] = useState("");
  const names = options.filter(option => (option.name + " " + option.label).toLowerCase().includes(search.toLowerCase().trim()));
  const all = t("core.ui.pipelines.telemetry.aggregate.scope", {}, "All flows");
  const selected = !value.length ? all : value.length === 1
    ? options.find(option => option.name === value[0])?.label ?? value[0]
    : t("core.metrics.selected", { count: value.length }, "{{count}} flows");
  return (
    <>
      <button className="pillButton metricsFilter" type="button" onClick={() => { setSearch(""); setDraft(value); }}
        aria-haspopup="dialog" title={t("core.metrics.choose", {}, "Filter flows")}>
        <Icon name="sliders" /><span>{selected}</span><Icon name="chevron-down" />
      </button>
      <Modal open={draft !== null} title={t("core.metrics.choose", {}, "Filter flows")}
        onClose={() => setDraft(null)} panelStyle={{ width: "min(440px, 96vw)" }} bodyClassName="metricsFilterPanel">
        {draft && <>
          <input type="search" aria-label={t("core.metrics.find", {}, "Search for a flow")}
            placeholder={t("core.metrics.find", {}, "Search for a flow")} value={search} onChange={event => setSearch(event.target.value)} />
          <label><input type="checkbox" checked={!draft.length} onChange={() => setDraft([])} />{all}</label>
          <div className="metricsFilterList">
            {!names.length && <p>{t("core.metrics.no_match", {}, "No matching flows.")}</p>}
            {names.map(({ name, label }) => (
              <label key={name}>
                <input type="checkbox" value={name} checked={draft.includes(name)}
                  onChange={event => setDraft(event.target.checked ? [...draft, name] : draft.filter(item => item !== name))} />
                <span>{label}{name !== label && <small>{name}</small>}</span>
              </label>
            ))}
          </div>
          <button className="pillButton pillButtonPrimary" type="button" onClick={() => { onChange(draft); setDraft(null); }}>
            {t("core.actions.apply")}
          </button>
        </>}
      </Modal>
    </>
  );
}

export function ActivityMetrics({ initialPipeline, ...props }: Props): React.ReactElement {
  const { t, locale } = i18n.useI18n();
  const [options, setOptions] = useState<FlowOption[]>([]);
  const [operators, setOperators] = useState<PipelineOperatorDefinition[] | null>(null);
  const [pipelineNames, setPipelineNames] = useState(() => props.readingState?.pipelineNames ?? (initialPipeline ? [initialPipeline] : ALL_FLOWS));
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const focused = Boolean(props.activeNotificationId);
  const targets = useMemo(() => buildTelemetryMetricTargets(operators ?? [], [], true, locale), [operators, locale]);

  useEffect(() => {
    if (props.readingState) props.readingState.pipelineNames = pipelineNames;
  }, [props.readingState, pipelineNames]);

  useEffect(() => {
    if (focused || operators) return;
    const controller = new AbortController();
    const options = { signal: controller.signal };
    setFailed(false);
    Promise.all([listPipelineOperators(options), listPipelines(options)])
      .then(([definitions, pipelines]) => {
        if (controller.signal.aborted) return;
        setOperators(definitions);
        setPipelineNames(names => names.filter(name => pipelines.some(item => item.name === name)));
        setOptions(pipelines.map(({ name, display_name }) => ({ name, label: display_name || name }))
          .sort((a, b) => a.label.localeCompare(b.label)));
      })
      .catch(error => { if (!controller.signal.aborted && !isAbortError(error)) setFailed(true); });
    return () => controller.abort();
  }, [attempt, focused, operators]);

  return (
    <section className="activityMetrics" aria-label={t("core.metrics.title", {}, "Metrics")}>
      <div className="metricsHeading">
        <h2>{t(focused ? "core.metrics.focus" : "core.metrics.title")}</h2>
        {!focused && operators && <FlowFilter options={options} value={pipelineNames} onChange={setPipelineNames} />}
      </div>
      {focused && <MetricsTimeline key={props.activeNotificationId} targets={[]} pipelineNames={ALL_FLOWS}
        live activeNotificationId={props.activeNotificationId} onOpenNotification={props.onOpenNotification} />}
      {operators ? (
        <MetricsTimeline targets={targets} pipelineNames={pipelineNames} {...props} activeNotificationId={null} suspended={focused} />
      ) : focused ? null : failed ? (
        <div role="alert" className="pipelinesInlineError">
          {t("core.metrics.unavailable", {}, "Could not load this interval. Try refreshing.")}
          <button className="pillButton" type="button" onClick={() => setAttempt(value => value + 1)}>{t("core.actions.retry")}</button>
        </div>
      ) : <div role="status">{t("core.ui.pipelines.telemetry.loading", {}, "Loading telemetry…")}</div>}
    </section>
  );
}
