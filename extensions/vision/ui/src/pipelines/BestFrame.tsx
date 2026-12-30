import React from "react";
import { useManualPanel } from "../../../../../frontend/packages/pipeline-ui/ManualPanel";
import { PipelinesNumberInput } from "../../../../../frontend/packages/pipeline-ui/PipelinesNumberInput";

type Strategy = "visual" | "detections" | "passage";
type Policy = "window" | "improvement" | "score_only";

const visualWeights = { sharpness: .5, exposure: .2, stability: .3 };
const objectWeights = { sharpness: .35, exposure: .15, confidence: .15, size: .2, visibility: .15 };
const defaultPolicy = (strategy: Strategy) => strategy === "passage" ? "improvement" : "window";
const defaultAge = (strategy: unknown) => strategy === "detections" ? 1500 : 400;

function selectionDefaults(previous: Record<string, unknown>, strategy: Strategy, policy: Policy) {
  const windowed = policy === "window";
  const sameProfile = (previous.strategy ?? "visual") === strategy;
  const sameCriteria = ((previous.strategy ?? "visual") === "visual") === (strategy === "visual");
  const age = previous.maximum_age_ms == null || previous.maximum_age_ms === defaultAge(previous.strategy)
    ? defaultAge(strategy) : previous.maximum_age_ms;
  return {
    ...previous,
    strategy,
    policy,
    target_fps: windowed ? previous.target_fps ?? 1 : null,
    maximum_age_ms: windowed ? age : null,
    emit_first: windowed ? (sameProfile ? previous.emit_first : null) ?? (strategy === "visual") : null,
    minimum_improvement: policy === "improvement" ? previous.minimum_improvement ?? .05 : null,
    region: strategy === "visual" ? previous.region ?? "auto" : "auto",
    weights: sameCriteria && previous.weights ? previous.weights : strategy === "visual" ? visualWeights : objectWeights,
  };
}

function suggestedStrategy(inputs: readonly {
  operatorId: string; capabilities: readonly string[]; emitMode?: string;
}[]): Strategy | "events" | undefined {
  for (const { operatorId, capabilities, emitMode } of inputs) {
    if (operatorId === "vision.track") return "passage";
    if (operatorId === "vision.detect") {
      if (emitMode === "annotate" || emitMode === "filter") return "detections";
      return emitMode === "events" ? "events" : undefined;
    }
    if (operatorId === "vision.synthetic_detection_source") return "detections";
    if (operatorId === "camera.source") return "visual";
    if (capabilities.includes("event") || capabilities.includes("split_stream")) return;
  }
}

export function BestFrameConfigCard() {
  const { i18n, config, editors, showAdvanced, onUpdateConfig, openTelemetry } = useManualPanel();
  const { t, locale } = i18n.useI18n();
  const text = (key: string, params?: Record<string, unknown>) => t(`ext.vision.bestFrame.${key}`, params);
  const set = (key: string, value: unknown) => onUpdateConfig(previous => ({ ...previous, [key]: value }));
  const strategy = (config.strategy ?? "visual") as Strategy;
  const policy = (config.policy ?? defaultPolicy(strategy)) as Policy;
  const suggest = React.useMemo(() => suggestedStrategy(editors.inputPath?.() ?? []), [editors.inputPath]);
  const chooseStrategy = (next: Strategy) => onUpdateConfig(previous =>
    selectionDefaults(previous, next, previous.policy === "score_only" ? "score_only" : defaultPolicy(next)));
  const rate = Number(config.target_fps ?? 1);
  const age = Number(config.maximum_age_ms ?? defaultAge(strategy));
  const minimum = Number(config.minimum_improvement ?? .05);
  const invalidAge = age < 50 || age > 10000 || !Number.isInteger(age);
  const invalidMinimum = minimum < 0 || minimum > 1 || !Number.isFinite(minimum);
  const defaults = strategy === "visual" ? visualWeights : objectWeights;
  const weights: Record<string, number> = config.weights && typeof config.weights === "object"
    ? config.weights as Record<string, number> : defaults;
  const criteria = Object.keys(defaults);
  const total = criteria.reduce((sum, key) => sum + (weights[key] ?? 0), 0);
  const format = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 });

  return <div className="pipelinesOperatorConfigCard">
    <label className="pipelinesLabel">
      <span>{text("strategy")}</span>
      <select className="pipelinesSelect" value={strategy} onChange={event => chooseStrategy(event.target.value as Strategy)}>
        {["visual", "detections", "passage"].map(key => <option key={key} value={key}>{text(key)}</option>)}
      </select>
    </label>
    <div className="pipelinesStepHint">{text(suggest === "events" ? "events_hint" : `${strategy}_hint`)}</div>
    {suggest && suggest !== "events" && suggest !== strategy && <button className="pillButton" type="button"
      style={{ whiteSpace: "normal", height: "auto", minHeight: 34 }} onClick={() => chooseStrategy(suggest)}>
      {text("use_suggestion", { strategy: text(suggest) })}
    </button>}
    <label className="pipelinesLabel">
      <span>{text("input")}</span>
      <input className="pipelinesInput" type="text" maxLength={128} value={String(config.input_artifact_name ?? "main")}
        placeholder="main" onChange={event => set("input_artifact_name", event.target.value)} />
    </label>
    <label className="pipelinesLabel">
      <span>{text("policy")}</span>
      <select className="pipelinesSelect" value={policy} onChange={event => {
        const next = event.target.value as Policy;
        onUpdateConfig(previous => selectionDefaults(previous, strategy, next));
      }}>
        <option value={defaultPolicy(strategy)}>{text(defaultPolicy(strategy))}</option>
        <option value="score_only">{text("score_only")}</option>
      </select>
    </label>
    {policy === "score_only" && <div className="pipelinesStepHint">{text("score_hint")}</div>}
    {policy === "window" && <>
      <label className="pipelinesLabel">
        <span>{text("rate")}</span>
        <PipelinesNumberInput className="pipelinesInput" value={rate} min={.5} max={60} step="any"
          aria-invalid={rate < .5 || rate > 60} onChange={value => set("target_fps", value)} />
      </label>
      {rate >= .5 && rate <= 60
        ? <div className="pipelinesStepHint">
            {text("period", { milliseconds: format.format(1000 / rate) })}
            {!invalidAge && age < 1000 / rate && <> {text("recent", { milliseconds: format.format(age) })}</>}
          </div>
        : <div className="pipelinesInlineError" role="alert">{text("rate_range")}</div>}
      <label className="pipelinesCheckboxRow">
        <input type="checkbox" checked={Boolean(config.emit_first ?? (strategy === "visual"))}
          onChange={event => set("emit_first", event.target.checked)} />
        <span>{text("first")}</span>
      </label>
    </>}
    {policy === "improvement" && <>
      <label className="pipelinesLabel">
        <span>{text("minimum")}</span>
        <PipelinesNumberInput className="pipelinesInput" value={minimum} min={0} max={1} step="any"
          aria-invalid={invalidMinimum} onChange={value => set("minimum_improvement", value)} />
      </label>
      {invalidMinimum && <div className="pipelinesInlineError" role="alert">{text("minimum_range")}</div>}
      <div className="pipelinesStepHint">{text("improvement_hint")}</div>
    </>}
    {strategy === "visual" && <label className="pipelinesLabel">
      <span>{text("region")}</span>
      <select className="pipelinesSelect" value={String(config.region ?? "auto")} onChange={event => set("region", event.target.value)}>
        <option value="auto">{text("auto")}</option>
        <option value="full">{text("full")}</option>
      </select>
    </label>}
    {showAdvanced && <>
      <div className="sectionDivider" />
      {policy === "window" && <div>
        <div className="pipelinesScalarLabelHeader">
          <label className="pipelinesLabel">
            <span>{text("age")}</span>
            <PipelinesNumberInput key={strategy} className="pipelinesInput" min={50} max={10000} step={1} value={age}
              aria-invalid={invalidAge} onChange={value => set("maximum_age_ms", value)} />
          </label>
          {openTelemetry && <button className="iconButton pipelinesTelemetryFieldButton" type="button"
            aria-label={t("core.ui.pipelines.telemetry.field.open_histogram")}
            onClick={() => openTelemetry({ configKey: "maximum_age_ms", metricId: "best_frame.age_ms", label: text("age"), value: age })}>
            <i className="fa-solid fa-chart-column" aria-hidden="true" />
          </button>}
        </div>
        {invalidAge && <div className="pipelinesInlineError" role="alert">{text("age_range")}</div>}
        <div className="pipelinesStepHint">{text("age_hint")}</div>
      </div>}
      <div className="pipelinesScalarLabelHeader" style={{ flexWrap: "wrap" }}>
        <strong>{text("weights")}</strong>
        <button className="pillButton" type="button" onClick={() => set("weights", defaults)}>{text("reset")}</button>
      </div>
      <div className="pipelinesStepHint">{text("weights_hint")}</div>
      <div className="pipelinesScalarGrid">
        {criteria.map(key => <label key={strategy + "." + key} className="pipelinesLabel pipelinesScalarLabel">
          <span>{text(key)}{total > 0 && ` · ${format.format(100 * (weights[key] ?? 0) / total)}%`}</span>
          <PipelinesNumberInput className="pipelinesInput" min={0} step="any" aria-label={text(key)} aria-invalid={weights[key] < 0}
            value={Number(((weights[key] ?? 0) * 100).toFixed(6))}
            onChange={value => onUpdateConfig(previous => ({
              ...previous, weights: { ...((previous.weights ?? defaults) as Record<string, number>), [key]: value / 100 },
            }))} />
        </label>)}
      </div>
      {(total <= 0 || criteria.some(key => weights[key] < 0)) && <div className="pipelinesInlineError" role="alert">{text("empty_weights")}</div>}
    </>}
  </div>;
}
