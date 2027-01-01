import type { PipelineOperatorDefinition, PipelineOperatorTelemetryMetric } from "../../../util/api";

export type MetricTarget = {
  seriesKey: string; nodeId: string; metricId: string; label: string;
  unit: string; minimum: number; maximum: number;
};

export function buildTelemetryMetricTargets(
  operators: PipelineOperatorDefinition[],
  steps: { operatorId: string; nodeId: string }[],
  aggregate: boolean,
  locale: string,
): MetricTarget[] {
  const definitions = new Map(operators.map(item => [item.id, item]));
  const targets = new Map<string, MetricTarget>();
  const add = (metric: PipelineOperatorTelemetryMetric, nodeId: string) => {
    const seriesKey = `${metric.id}:${nodeId}`;
    const label = metric.labels?.[locale] ?? metric.labels?.[locale.split("-")[0]] ?? metric.label;
    if (!targets.has(seriesKey)) targets.set(seriesKey, {
      seriesKey, nodeId, metricId: metric.id,
      label: metric.unit ? `${label} (${metric.unit})` : label,
      unit: metric.unit, minimum: metric.minimum, maximum: metric.maximum,
    });
  };
  if (aggregate) {
    for (const operator of operators) for (const metric of operator.telemetry_metrics ?? []) add(metric, "__aggregate__");
  } else {
    for (const step of steps) for (const metric of definitions.get(step.operatorId)?.telemetry_metrics ?? []) add(metric, step.nodeId);
  }
  const counts = new Map<string, number>();
  for (const target of targets.values()) counts.set(target.metricId, (counts.get(target.metricId) ?? 0) + 1);
  return [...targets.values()].map(target => ({ ...target,
    label: (counts.get(target.metricId) ?? 0) > 1 ? `${target.label} · ${target.nodeId}` : target.label,
  }));
}
