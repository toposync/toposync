import React, { useMemo, useState } from "react";
import type { PipelineOperatorDefinition } from "../../../util/api";
import { i18n } from "../../../util/i18n";
import { Icon } from "../../Icon";
import { MetricsTimeline } from "./MetricsTimeline";
import { buildTelemetryMetricTargets } from "./telemetryMetrics";
import type { InteractiveStep } from "./types";

type Props = {
  operators: PipelineOperatorDefinition[];
  pipelineName: string | null;
  steps: InteractiveStep[];
  externalRefreshNonce?: number;
  resetting?: boolean;
  onReset?: () => void | Promise<void>;
};

const DIAGNOSTIC_RANGES = { short: 2 * 3600, default: 24 * 3600, long: 3 * 24 * 3600 };

export function PipelineTelemetryOverviewCard({
  operators, pipelineName, steps, externalRefreshNonce, resetting, onReset,
}: Props): React.ReactElement {
  const { t, locale } = i18n.useI18n();
  const [rangeSeconds, setRangeSeconds] = useState(DIAGNOSTIC_RANGES.default);
  const targets = useMemo(() => buildTelemetryMetricTargets(operators, steps, false, locale), [operators, steps, locale]);
  const pipelineNames = useMemo(() => pipelineName ? [pipelineName] : [], [pipelineName]);
  const resetLabel = resetting
    ? t("core.ui.pipelines.telemetry.overview.resetting", {}, "Clearing…")
    : t("core.ui.pipelines.telemetry.overview.reset", {}, "Clear stats & telemetry");

  return (
    <div className="card">
      <div className="cardTitle">{t("core.ui.pipelines.telemetry.overview.title", {}, "Telemetry timeline")}</div>
      <div className="cardBody">
        <div className="pipelinesModes">
          {Object.entries(DIAGNOSTIC_RANGES).map(([key, seconds]) => (
            <button key={key} className={"pillButton" + (rangeSeconds === seconds ? " isActive" : "")}
              type="button" aria-pressed={rangeSeconds === seconds} onClick={() => setRangeSeconds(seconds)}>
              {t("core.ui.pipelines.telemetry.overview.range." + key)}
            </button>
          ))}
        </div>
        {pipelineName && <MetricsTimeline pipelineNames={pipelineNames} targets={targets}
          diagnosticSeconds={rangeSeconds} externalRefreshNonce={externalRefreshNonce} />}
        {onReset && pipelineName && (
          <div className="rowWrap" style={{ justifyContent: "flex-end", marginTop: 10 }}>
            <button className="iconButton" type="button" disabled={Boolean(resetting)} aria-label={resetLabel} title={resetLabel}
              onClick={() => {
                if (confirm(t("core.ui.pipelines.telemetry.overview.confirm_reset", { name: pipelineName }))) void onReset();
              }}>
              <Icon name={resetting ? "rotate" : "broom"} className={resetting ? "fa-spin" : undefined} />
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
