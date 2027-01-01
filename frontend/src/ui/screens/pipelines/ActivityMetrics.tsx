import React, { useEffect, useMemo, useState } from "react";
import { isAbortError, listPipelineOperators, type PipelineOperatorDefinition } from "../../../util/api";
import { i18n } from "../../../util/i18n";
import type { NotificationTimeRange } from "../../../util/notificationPeriod";
import { FlowFilter, type FlowSelection } from "../../activity/FlowFilter";
import { MetricsTimeline, type MetricsReadingState } from "./MetricsTimeline";
import { buildTelemetryMetricTargets } from "./telemetryMetrics";

export type { MetricsReadingState } from "./MetricsTimeline";

const ALL_FLOWS: string[] = [];

type Props = {
  timeRange?: NotificationTimeRange;
  live: boolean;
  onApplyRange: (startSeconds: number, endSeconds: number) => void;
  flows: FlowSelection;
  readingState?: MetricsReadingState;
  onOpenNotification?: (id: string) => void;
  activeNotificationId?: string | null;
};

export function ActivityMetrics({ flows, ...props }: Props): React.ReactElement {
  const { t, locale } = i18n.useI18n();
  const [operators, setOperators] = useState<PipelineOperatorDefinition[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const focused = Boolean(props.activeNotificationId);
  const targets = useMemo(() => buildTelemetryMetricTargets(operators ?? [], [], true, locale), [operators, locale]);

  useEffect(() => {
    if (focused || operators) return;
    const controller = new AbortController();
    const options = { signal: controller.signal };
    setFailed(false);
    listPipelineOperators(options)
      .then(definitions => { if (!controller.signal.aborted) setOperators(definitions); })
      .catch(error => { if (!controller.signal.aborted && !isAbortError(error)) setFailed(true); });
    return () => controller.abort();
  }, [attempt, focused, operators]);

  return (
    <section className="activityMetrics" aria-label={t("core.metrics.title", {}, "Metrics")}>
      <div className="metricsHeading">
        <h2>{t(focused ? "core.metrics.focus" : "core.metrics.title")}</h2>
        {!focused && operators && <FlowFilter {...flows} />}
      </div>
      {focused && <MetricsTimeline key={props.activeNotificationId} targets={[]} pipelineNames={ALL_FLOWS}
        live activeNotificationId={props.activeNotificationId} onOpenNotification={props.onOpenNotification} />}
      {operators ? (
        <MetricsTimeline targets={targets} pipelineNames={flows.names} {...props} activeNotificationId={null} suspended={focused} />
      ) : focused ? null : failed ? (
        <div role="alert" className="pipelinesInlineError">
          {t("core.metrics.unavailable", {}, "Could not load this interval. Try refreshing.")}
          <button className="pillButton" type="button" onClick={() => setAttempt(value => value + 1)}>{t("core.actions.retry")}</button>
        </div>
      ) : <div role="status">{t("core.ui.pipelines.telemetry.loading", {}, "Loading telemetry…")}</div>}
    </section>
  );
}
