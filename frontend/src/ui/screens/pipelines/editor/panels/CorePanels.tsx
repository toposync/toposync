import React, { useEffect, useMemo, useState } from "react";
import Select, { type MultiValue, type SingleValue } from "react-select";
import CreatableSelect from "react-select/creatable";

import {
  type PipelineStorageSummary,
  type PipelineOperatorDefinition,
} from "../../../../../util/api";
import {
  buildPacketArtifactSuggestions,
  buildScheduleWeekdayOptions,
  pipelinesReactSelectStyles,
  buildYoloCategoryOptions,
} from "../../constants";
import type { InteractiveStep, SelectOption } from "../../types";
import { isRecord, safeJsonParse, textConfigValue } from "../../utils";
import { i18n } from "../../../../../util/i18n";
import { PipelinesNumberInput } from "../PipelinesNumberInput";
import type { PipelineStepSnapshotKey } from "./pipelineStepSnapshots";
import { FilterExpressionEditor } from "./FilterExpressionEditor";
import { buildFilterExpressionUpstreamContext } from "./filterExpressionContext";
import { buildPipelineStepSnapshotUrl } from "./pipelineStepSnapshots";
import {
  bytesToGiBValue,
  findStorageLayerForNode,
  formatStorageBytes,
  formatStorageTime,
  giBToBytes,
  loadCachedPipelineStorage,
} from "../../storageMetrics";

type UpdateConfig = (updater: (config: Record<string, unknown>) => Record<string, unknown>) => void;

type ScheduleGateProps = {
  config: Record<string, unknown>;
  showAdvanced: boolean;
  onUpdateConfig: UpdateConfig;
};

export function ScheduleGateConfigCard({ config, showAdvanced, onUpdateConfig }: ScheduleGateProps): React.ReactElement {
  const { t } = i18n.useI18n();
  const enabled = Boolean((config as any).enabled ?? true);
  const timezone = textConfigValue((config as any).timezone);
  const weekdaysRaw = (config as any).weekdays;
  const weekdayValues = Array.isArray(weekdaysRaw)
    ? weekdaysRaw.map((value: any) => String(value || "").trim().toLowerCase()).filter((value: string) => value.length > 0)
    : ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
  const uniqueWeekdayValues = [...new Set(weekdayValues)];
  const weekdayOptions = buildScheduleWeekdayOptions(t);
  const selectedWeekdayOptions = uniqueWeekdayValues.map((value) => weekdayOptions.find((option) => option.value === value) ?? { value, label: value });

  const startTimeRaw = String((config as any).start_time ?? "00:00").trim() || "00:00";
  const endTimeRaw = String((config as any).end_time ?? "00:00").trim() || "00:00";
  const startTimeValue = startTimeRaw.length >= 5 ? startTimeRaw.slice(0, 5) : "00:00";
  const endTimeValue = endTimeRaw.length >= 5 ? endTimeRaw.slice(0, 5) : "00:00";

  return (
    <div className="pipelinesOperatorConfigCard">
      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.schedule_gate.enabled")}</span>
        <input
          type="checkbox"
          checked={enabled}
          onChange={(event) => {
            onUpdateConfig((prev) => ({ ...prev, enabled: event.target.checked }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.schedule_gate.days")}</span>
        <Select<SelectOption, true>
          noOptionsMessage={() => t("core.ui.pipelines.select.no_options")}
          loadingMessage={() => t("core.ui.pipelines.select.loading")}
          isMulti
          styles={pipelinesReactSelectStyles}
          options={weekdayOptions}
          value={selectedWeekdayOptions}
          placeholder={t("core.ui.pipelines.panels.schedule_gate.days_placeholder")}
          onChange={(value: MultiValue<SelectOption>) => {
            onUpdateConfig((prev) => ({
              ...prev,
              weekdays: value.map((item) => item.value),
            }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.schedule_gate.start_time")}</span>
        <input
          className="pipelinesInput"
          type="time"
          step={60}
          value={startTimeValue}
          onChange={(event) => {
            const nextValue = String(event.target.value || "00:00");
            onUpdateConfig((prev) => ({ ...prev, start_time: nextValue }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.schedule_gate.end_time")}</span>
        <input
          className="pipelinesInput"
          type="time"
          step={60}
          value={endTimeValue}
          onChange={(event) => {
            const nextValue = String(event.target.value || "00:00");
            onUpdateConfig((prev) => ({ ...prev, end_time: nextValue }));
          }}
        />
      </label>
      <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.schedule_gate.hint")}</div>

      {showAdvanced ? (
        <label className="pipelinesLabel">
          <span>{t("core.ui.pipelines.panels.schedule_gate.timezone_optional")}</span>
          <input
            className="pipelinesInput"
            type="text"
            value={timezone}
            placeholder={t("core.ui.pipelines.panels.schedule_gate.timezone_placeholder")}
            onChange={(event) => {
              const nextValue = String(event.target.value ?? "");
              onUpdateConfig((prev) => ({ ...prev, timezone: nextValue }));
            }}
          />
        </label>
      ) : null}
    </div>
  );
}

type CategoryGateProps = {
  config: Record<string, unknown>;
  onUpdateConfig: UpdateConfig;
};

export function CategoryGateConfigCard({ config, onUpdateConfig }: CategoryGateProps): React.ReactElement {
  const { t } = i18n.useI18n();
  const modeRaw = String((config as any).mode ?? "include").trim().toLowerCase() || "include";
  const mode = modeRaw === "exclude" ? "exclude" : "include";
  const categoriesRaw = (config as any).categories;
  const categories = Array.isArray(categoriesRaw)
    ? categoriesRaw.map((value: any) => String(value || "").trim().toLowerCase()).filter((value: string) => value.length > 0)
    : [];
  const categoryOptions = buildYoloCategoryOptions(t);
  const selectedCategoryOptions = categories.map((value) => categoryOptions.find((opt) => opt.value === value) ?? { value, label: value });

  return (
    <div className="pipelinesOperatorConfigCard">
      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.category_gate.mode")}</span>
        <select
          className="pipelinesSelect"
          value={mode}
          onChange={(event) => {
            const nextMode = String(event.target.value || "include").trim().toLowerCase();
            onUpdateConfig((prev) => ({ ...prev, mode: nextMode === "exclude" ? "exclude" : "include" }));
          }}
        >
          <option value="include">{t("core.ui.pipelines.panels.category_gate.mode.include_only")}</option>
          <option value="exclude">{t("core.ui.pipelines.panels.category_gate.mode.exclude")}</option>
        </select>
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.category_gate.categories")}</span>
        <CreatableSelect<SelectOption, true>
          formatCreateLabel={(value) => t("core.ui.pipelines.select.create", { value })}
          noOptionsMessage={() => t("core.ui.pipelines.select.no_options")}
          loadingMessage={() => t("core.ui.pipelines.select.loading")}
          isMulti
          styles={pipelinesReactSelectStyles}
          options={categoryOptions}
          value={selectedCategoryOptions}
          placeholder={t("core.ui.pipelines.panels.category_gate.categories_placeholder")}
          onChange={(value: MultiValue<SelectOption>) => {
            onUpdateConfig((prev) => ({
              ...prev,
              categories: value.map((item) => item.value),
            }));
          }}
        />
      </label>
      <div className="pipelinesStepHint">
        {t("core.ui.pipelines.panels.category_gate.hint")}
      </div>
    </div>
  );
}

type FilterProps = {
  config: Record<string, unknown>;
  steps: InteractiveStep[];
  index: number;
  operatorsById: Record<string, PipelineOperatorDefinition>;
  onUpdateConfig: UpdateConfig;
};

export function FilterConfigCard({ config, steps, index, operatorsById, onUpdateConfig }: FilterProps): React.ReactElement {
  const { t } = i18n.useI18n();
  const presetId = String((config as any).preset_id ?? "").trim();
  const expression = textConfigValue((config as any).expression);
  const invert = Boolean((config as any).invert ?? false);
  const upstreamContext = useMemo(
    () => buildFilterExpressionUpstreamContext(steps, index, operatorsById),
    [index, operatorsById, steps],
  );

  const categoriesRaw = (config as any).categories;
  const categories = Array.isArray(categoriesRaw)
    ? categoriesRaw.map((value: any) => String(value || "").trim().toLowerCase()).filter((value: string) => value.length > 0)
    : [];
  const categoryOptions = buildYoloCategoryOptions(t);
  const selectedCategoryOptions = categories.map((value) => categoryOptions.find((opt) => opt.value === value) ?? { value, label: value });

  const lifecyclesRaw = (config as any).lifecycles;
  const lifecycles = Array.isArray(lifecyclesRaw)
    ? lifecyclesRaw.map((value: any) => String(value || "").trim().toLowerCase()).filter((value: string) => value.length > 0)
    : [];
  const lifecycleOptions: SelectOption[] = [
    { value: "open", label: t("core.ui.pipelines.lifecycle.open") },
    { value: "update", label: t("core.ui.pipelines.lifecycle.update") },
    { value: "close", label: t("core.ui.pipelines.lifecycle.close") },
  ];
  const selectedLifecycleOptions = lifecycles.map((value) => lifecycleOptions.find((opt) => opt.value === value) ?? { value, label: value });

  const artifactNamesRaw = (config as any).artifact_names;
  const artifactNames = Array.isArray(artifactNamesRaw)
    ? artifactNamesRaw.map((value: any) => String(value || "").trim()).filter((value: string) => value.length > 0)
    : [];
  const packetArtifactSuggestions = useMemo(() => {
    const defaults = buildPacketArtifactSuggestions(t);
    const optionByValue = new Map(defaults.map((option) => [String(option.value || "").trim(), option] as const));
    const orderedValues = [
      ...upstreamContext.artifactNames,
      ...defaults.map((option) => String(option.value || "").trim()),
    ];
    const merged: SelectOption[] = [];
    const seen = new Set<string>();
    for (const rawValue of orderedValues) {
      const value = String(rawValue || "").trim();
      if (!value || seen.has(value)) continue;
      seen.add(value);
      merged.push(optionByValue.get(value) ?? { value, label: value });
    }
    return merged;
  }, [t, upstreamContext.artifactNames]);
  const selectedArtifactOptions = artifactNames.map(
    (value) => packetArtifactSuggestions.find((opt) => opt.value === value) ?? { value, label: value },
  );

  const presetOptions: Array<{ value: string; label: string; hint: string }> = [
    {
      value: "",
      label: t("core.ui.pipelines.panels.filter.preset.custom.label"),
      hint: t("core.ui.pipelines.panels.filter.preset.custom.hint"),
    },
    {
      value: "object_category_in",
      label: t("core.ui.pipelines.panels.filter.preset.object_category_in.label"),
      hint: t("core.ui.pipelines.panels.filter.preset.object_category_in.hint"),
    },
    {
      value: "object_category_not_in",
      label: t("core.ui.pipelines.panels.filter.preset.object_category_not_in.label"),
      hint: t("core.ui.pipelines.panels.filter.preset.object_category_not_in.hint"),
    },
    {
      value: "lifecycle_is",
      label: t("core.ui.pipelines.panels.filter.preset.lifecycle_is.label"),
      hint: t("core.ui.pipelines.panels.filter.preset.lifecycle_is.hint"),
    },
    {
      value: "has_artifact",
      label: t("core.ui.pipelines.panels.filter.preset.has_artifact.label"),
      hint: t("core.ui.pipelines.panels.filter.preset.has_artifact.hint"),
    },
  ];
  const presetSelected = presetOptions.find((opt) => opt.value === presetId) ?? presetOptions[0];

  return (
    <div className="pipelinesOperatorConfigCard">
      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.filter.preset")}</span>
        <select
          className="pipelinesSelect"
          value={presetSelected.value}
          onChange={(event) => {
            const nextPreset = String(event.target.value ?? "").trim();
            onUpdateConfig((prev) => ({
              ...prev,
              preset_id: nextPreset,
              // Avoid confusion: presets ignore expression.
              expression: nextPreset ? "" : String((prev as any).expression ?? ""),
            }));
          }}
        >
          {presetOptions.map((item) => (
            <option key={item.value || "expression"} value={item.value}>
              {item.label}
            </option>
          ))}
        </select>
      </label>
      <div className="pipelinesStepHint">{presetSelected.hint}</div>

      {presetSelected.value === "" ? (
        <>
          <div className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.filter.expression")}</span>
            <FilterExpressionEditor
              ariaLabel={t("core.ui.pipelines.panels.filter.expression")}
              value={expression}
              artifactSuggestions={packetArtifactSuggestions}
              payloadPathSuggestions={upstreamContext.payloadPathSuggestions}
              metadataPathSuggestions={upstreamContext.metadataPathSuggestions}
              onChange={(nextValue) => {
                onUpdateConfig((prev) => ({ ...prev, expression: nextValue }));
              }}
            />
          </div>
          <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.filter.expression_hint")}</div>
        </>
      ) : presetSelected.value === "object_category_in" || presetSelected.value === "object_category_not_in" ? (
        <label className="pipelinesLabel">
          <span>{t("core.ui.pipelines.panels.filter.categories")}</span>
          <CreatableSelect<SelectOption, true>
            formatCreateLabel={(value) => t("core.ui.pipelines.select.create", { value })}
            noOptionsMessage={() => t("core.ui.pipelines.select.no_options")}
            loadingMessage={() => t("core.ui.pipelines.select.loading")}
            isMulti
            styles={pipelinesReactSelectStyles}
            options={categoryOptions}
            value={selectedCategoryOptions}
            placeholder={t("core.ui.pipelines.panels.filter.categories_placeholder")}
            onChange={(value: MultiValue<SelectOption>) => {
              onUpdateConfig((prev) => ({
                ...prev,
                categories: value.map((item) => item.value),
              }));
            }}
          />
        </label>
      ) : presetSelected.value === "lifecycle_is" ? (
        <label className="pipelinesLabel">
          <span>{t("core.ui.pipelines.panels.filter.lifecycles")}</span>
          <Select<SelectOption, true>
            noOptionsMessage={() => t("core.ui.pipelines.select.no_options")}
            loadingMessage={() => t("core.ui.pipelines.select.loading")}
            isMulti
            styles={pipelinesReactSelectStyles}
            options={lifecycleOptions}
            value={selectedLifecycleOptions}
            placeholder={t("core.ui.pipelines.panels.filter.lifecycles_placeholder")}
            onChange={(value: MultiValue<SelectOption>) => {
              onUpdateConfig((prev) => ({
                ...prev,
                lifecycles: value.map((item) => item.value),
              }));
            }}
          />
        </label>
      ) : presetSelected.value === "has_artifact" ? (
        <label className="pipelinesLabel">
          <span>{t("core.ui.pipelines.panels.filter.artifacts")}</span>
          <CreatableSelect<SelectOption, true>
            formatCreateLabel={(value) => t("core.ui.pipelines.select.create", { value })}
            noOptionsMessage={() => t("core.ui.pipelines.select.no_options")}
            loadingMessage={() => t("core.ui.pipelines.select.loading")}
            isMulti
            styles={pipelinesReactSelectStyles}
            options={packetArtifactSuggestions}
            value={selectedArtifactOptions}
            placeholder={t("core.ui.pipelines.panels.filter.artifacts_placeholder")}
            onChange={(value: MultiValue<SelectOption>) => {
              onUpdateConfig((prev) => ({
                ...prev,
                artifact_names: value.map((item) => item.value),
              }));
            }}
          />
        </label>
      ) : null}

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.filter.invert")}</span>
        <input type="checkbox" checked={invert} onChange={(event) => onUpdateConfig((prev) => ({ ...prev, invert: event.target.checked }))} />
      </label>
      <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.filter.hint")}</div>
    </div>
  );
}

type ThrottleProps = {
  config: Record<string, unknown>;
  showAdvanced: boolean;
  onUpdateConfig: UpdateConfig;
};

export function ThrottleConfigCard({ config, showAdvanced, onUpdateConfig }: ThrottleProps): React.ReactElement {
  const { t } = i18n.useI18n();
  const intervalSeconds = Number((config as any).interval_seconds ?? 15.0);
  const modeRaw = String((config as any).mode ?? "first").trim().toLowerCase() || "first";
  const keyFieldRaw = String((config as any).key_field ?? "payload.subject.id").trim() || "payload.subject.id";

  return (
    <div className="pipelinesOperatorConfigCard">
      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.throttle.interval_seconds")}</span>
        <PipelinesNumberInput
          className="pipelinesInput"
          min={0.01}
          max={120}
          step={0.05}
          value={Number.isFinite(intervalSeconds) ? intervalSeconds : 15.0}
          onChange={(nextValue) => {
            onUpdateConfig((prev) => ({
              ...prev,
              interval_seconds: Math.max(0.01, Math.min(120, nextValue)),
            }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.throttle.mode")}</span>
        <select
          className="pipelinesSelect"
          value={modeRaw}
          onChange={(event) => {
            const nextMode = String(event.target.value || "first").trim().toLowerCase();
            onUpdateConfig((prev) => ({ ...prev, mode: nextMode }));
          }}
        >
          <option value="first">{t("core.ui.pipelines.panels.throttle.mode.first")}</option>
        </select>
      </label>

      {showAdvanced ? (
        <label className="pipelinesLabel">
          <span>{t("core.ui.pipelines.panels.throttle.key")}</span>
          <select
            className="pipelinesSelect"
            value={keyFieldRaw}
            onChange={(event) => {
              const nextKey = String(event.target.value || "stream_id").trim() || "stream_id";
              onUpdateConfig((prev) => ({ ...prev, key_field: nextKey }));
            }}
          >
            <option value="payload.subject.id">{t("core.ui.pipelines.panels.throttle.key.event_id")}</option>
            <option value="stream_id">{t("core.ui.pipelines.panels.throttle.key.stream_id")}</option>
            <option value="payload.correlation_id">{t("core.ui.pipelines.panels.throttle.key.correlation_id")}</option>
            <option value="payload.camera_id">{t("core.ui.pipelines.panels.throttle.key.camera_id")}</option>
          </select>
        </label>
      ) : null}

      <div className="pipelinesStepHint">
        {t("core.ui.pipelines.panels.throttle.hint")}
      </div>
    </div>
  );
}

type VelocityThrottleProps = {
  config: Record<string, unknown>;
  showAdvanced: boolean;
  onUpdateConfig: UpdateConfig;
};

type StationaryEventProps = {
  config: Record<string, unknown>;
  showAdvanced: boolean;
  onUpdateConfig: UpdateConfig;
};

export function StationaryEventConfigCard({
  config,
  showAdvanced,
  onUpdateConfig,
}: StationaryEventProps): React.ReactElement {
  const { t } = i18n.useI18n();
  const maxSpeedMpsRaw = Number((config as any).max_speed_mps ?? 1.0 / 3.6);
  const maxSpeedKmh = Number.isFinite(maxSpeedMpsRaw) ? maxSpeedMpsRaw * 3.6 : 1.0;
  const minStationarySeconds = Number((config as any).min_stationary_seconds ?? 1.25);
  const minValidSamples = Number((config as any).min_valid_samples ?? 3);
  const requireArrival = Boolean((config as any).require_arrival ?? false);
  const mergeMovingGapSeconds = Number((config as any).merge_moving_gap_seconds ?? 0);

  return (
    <div className="pipelinesOperatorConfigCard">
      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.stationary_event.evidence_source")}</span>
        <select className="pipelinesInput" value={String(config.evidence_source ?? "velocity")}
          onChange={event => {
            const value = event.target.value;
            onUpdateConfig(prev => ({ ...prev, evidence_source: value }));
          }}>
          {["velocity", "track_motion"].map(value => <option key={value} value={value}>
            {t(`core.ui.pipelines.panels.stationary_event.evidence_source.${value}`)}
          </option>)}
        </select>
      </label>
      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.stationary_event.max_speed")}</span>
        <PipelinesNumberInput
          className="pipelinesInput"
          min={0}
          max={4000}
          step={0.05}
          value={Number.isFinite(maxSpeedKmh) ? Math.max(0, maxSpeedKmh) : 1.0}
          onChange={(kmh) => {
            const mps = Number.isFinite(kmh) ? Math.max(0, kmh) / 3.6 : 0;
            onUpdateConfig((prev) => ({ ...prev, max_speed_mps: mps }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.stationary_event.min_stationary_seconds")}</span>
        <PipelinesNumberInput
          className="pipelinesInput"
          min={0}
          max={3600}
          step={0.25}
          value={Number.isFinite(minStationarySeconds) ? Math.max(0, minStationarySeconds) : 1.25}
          onChange={(seconds) => {
            onUpdateConfig((prev) => ({ ...prev, min_stationary_seconds: Number.isFinite(seconds) ? Math.max(0, seconds) : 0 }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.stationary_event.min_valid_samples")}</span>
        <PipelinesNumberInput
          className="pipelinesInput"
          min={1}
          max={10000}
          step={1}
          value={Number.isFinite(minValidSamples) ? Math.max(1, Math.round(minValidSamples)) : 3}
          onChange={(samples) => {
            onUpdateConfig((prev) => ({ ...prev, min_valid_samples: Number.isFinite(samples) ? Math.max(1, Math.round(samples)) : 1 }));
          }}
        />
      </label>

      <label className="pipelinesLabel pipelinesCheckboxLabel">
        <input
          type="checkbox"
          checked={requireArrival}
          onChange={(event) => {
            onUpdateConfig((prev) => ({ ...prev, require_arrival: event.target.checked }));
          }}
        />
        <span>{t("core.ui.pipelines.panels.stationary_event.require_arrival")}</span>
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.stationary_event.merge_moving_gap_seconds")}</span>
        <PipelinesNumberInput
          className="pipelinesInput"
          min={0}
          max={3600}
          step={0.25}
          value={Number.isFinite(mergeMovingGapSeconds) ? Math.max(0, mergeMovingGapSeconds) : 0}
          onChange={(seconds) => {
            onUpdateConfig((prev) => ({
              ...prev,
              merge_moving_gap_seconds: Number.isFinite(seconds) ? Math.max(0, seconds) : 0,
            }));
          }}
        />
      </label>

      <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.stationary_event.hint")}</div>

      {showAdvanced ? (
        <>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.stationary_event.key_field")}</span>
            <input
              className="pipelinesInput"
              value={textConfigValue((config as any).key_field) || "payload.subject.id"}
              onChange={(event) => onUpdateConfig((prev) => ({ ...prev, key_field: event.target.value }))}
            />
          </label>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.stationary_event.stopped_field")}</span>
            <input
              className="pipelinesInput"
              value={textConfigValue((config as any).stopped_field) || "payload.velocity.stopped"}
              onChange={(event) => onUpdateConfig((prev) => ({ ...prev, stopped_field: event.target.value }))}
            />
          </label>
        </>
      ) : null}
    </div>
  );
}

export function VelocityThrottleConfigCard({
  config,
  showAdvanced,
  onUpdateConfig,
}: VelocityThrottleProps): React.ReactElement {
  const { t } = i18n.useI18n();
  const movingIntervalSeconds = Number((config as any).moving_interval_seconds ?? 2.0);
  const stoppedIntervalSeconds = Number((config as any).stopped_interval_seconds ?? 300.0);
  const keyFieldRaw = String((config as any).key_field ?? "payload.subject.id").trim() || "payload.subject.id";
  const movingFieldRaw = textConfigValue((config as any).moving_field, "payload.velocity.moving");

  return (
    <div className="pipelinesOperatorConfigCard">
      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.velocity_throttle.moving_interval_seconds")}</span>
        <PipelinesNumberInput
          className="pipelinesInput"
          min={0.01}
          max={3600}
          step="any"
          value={Number.isFinite(movingIntervalSeconds) ? movingIntervalSeconds : 2.0}
          onChange={(nextValue) => {
            onUpdateConfig((prev) => ({
              ...prev,
              moving_interval_seconds: Math.max(0.01, Math.min(3600, nextValue)),
            }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.velocity_throttle.stopped_interval_seconds")}</span>
        <PipelinesNumberInput
          className="pipelinesInput"
          min={0.01}
          max={3600}
          step="any"
          value={Number.isFinite(stoppedIntervalSeconds) ? stoppedIntervalSeconds : 300.0}
          onChange={(nextValue) => {
            onUpdateConfig((prev) => ({
              ...prev,
              stopped_interval_seconds: Math.max(0.01, Math.min(3600, nextValue)),
            }));
          }}
        />
      </label>

      {showAdvanced ? (
        <>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.throttle.key")}</span>
            <select
              className="pipelinesSelect"
              value={keyFieldRaw}
              onChange={(event) => {
                const nextKey = String(event.target.value || "stream_id").trim() || "stream_id";
                onUpdateConfig((prev) => ({ ...prev, key_field: nextKey }));
              }}
            >
              <option value="payload.subject.id">{t("core.ui.pipelines.panels.throttle.key.event_id")}</option>
              <option value="stream_id">{t("core.ui.pipelines.panels.throttle.key.stream_id")}</option>
              <option value="payload.correlation_id">{t("core.ui.pipelines.panels.throttle.key.correlation_id")}</option>
              <option value="payload.camera_id">{t("core.ui.pipelines.panels.throttle.key.camera_id")}</option>
            </select>
          </label>

          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.velocity_throttle.moving_field")}</span>
            <input
              className="pipelinesInput"
              type="text"
              value={movingFieldRaw}
              onChange={(event) => {
                onUpdateConfig((prev) => ({ ...prev, moving_field: event.target.value }));
              }}
            />
          </label>

          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.velocity_throttle.default_moving")}</span>
            <input
              type="checkbox"
              checked={Boolean((config as any).default_moving ?? true)}
              onChange={(event) => onUpdateConfig((prev) => ({ ...prev, default_moving: event.target.checked }))}
            />
          </label>
        </>
      ) : null}

      <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.velocity_throttle.hint")}</div>
    </div>
  );
}

type DebounceProps = {
  config: Record<string, unknown>;
  showAdvanced: boolean;
  onUpdateConfig: UpdateConfig;
};

export function DebounceConfigCard({ config, showAdvanced, onUpdateConfig }: DebounceProps): React.ReactElement {
  const { t } = i18n.useI18n();
  const quietSeconds = Number((config as any).quiet_period_seconds ?? 1.0);
  const modeRaw = String((config as any).mode ?? "first").trim().toLowerCase() || "first";
  const keyFieldRaw = String((config as any).key_field ?? "payload.subject.id").trim() || "payload.subject.id";

  return (
    <div className="pipelinesOperatorConfigCard">
      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.debounce.quiet_period_seconds")}</span>
        <PipelinesNumberInput
          className="pipelinesInput"
          min={0.01}
          max={120}
          step={0.05}
          value={Number.isFinite(quietSeconds) ? quietSeconds : 1.0}
          onChange={(nextValue) => {
            onUpdateConfig((prev) => ({
              ...prev,
              quiet_period_seconds: Math.max(0.01, Math.min(120, nextValue)),
            }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.debounce.mode")}</span>
        <select
          className="pipelinesSelect"
          value={modeRaw}
          onChange={(event) => {
            const nextMode = String(event.target.value || "first").trim().toLowerCase();
            onUpdateConfig((prev) => ({ ...prev, mode: nextMode }));
          }}
        >
          <option value="first">{t("core.ui.pipelines.panels.debounce.mode.first")}</option>
        </select>
      </label>

      {showAdvanced ? (
        <label className="pipelinesLabel">
          <span>{t("core.ui.pipelines.panels.debounce.key")}</span>
          <select
            className="pipelinesSelect"
            value={keyFieldRaw}
            onChange={(event) => {
              const nextKey = String(event.target.value || "stream_id").trim() || "stream_id";
              onUpdateConfig((prev) => ({ ...prev, key_field: nextKey }));
            }}
          >
            <option value="payload.subject.id">{t("core.ui.pipelines.panels.debounce.key.event_id")}</option>
            <option value="stream_id">{t("core.ui.pipelines.panels.debounce.key.stream_id")}</option>
            <option value="payload.correlation_id">{t("core.ui.pipelines.panels.debounce.key.correlation_id")}</option>
            <option value="payload.camera_id">{t("core.ui.pipelines.panels.debounce.key.camera_id")}</option>
          </select>
        </label>
      ) : null}

      <div className="pipelinesStepHint">
        {t("core.ui.pipelines.panels.debounce.hint")}
      </div>
    </div>
  );
}

type DebugProps = {
  config: Record<string, unknown>;
  pipelineName: string | null;
  steps: InteractiveStep[];
  index: number;
  showAdvanced: boolean;
  onUpdateConfig: UpdateConfig;
};

function parseInteractiveStepConfig(step: InteractiveStep): Record<string, unknown> {
  const parsed = safeJsonParse(step.configText || "{}");
  if (!parsed.ok) return {};
  if (!isRecord(parsed.data)) return {};
  return parsed.data as Record<string, unknown>;
}

function resolvePipelineStepSourceIdFromCameraSourceConfig(config: Record<string, unknown>): string | null {
  const cameraId = String((config as any).camera_id ?? "").trim();
  const sourceId = String((config as any).source_id ?? "").trim();
  if (cameraId) return sourceId ? `${cameraId}:${sourceId}` : cameraId;
  const rtspUrl = String((config as any).rtsp_url ?? "").trim();
  if (!rtspUrl) return null;
  return "camera:adhoc";
}

type DebugPreviewEligibility =
  | { enabled: true; key: PipelineStepSnapshotKey }
  | { enabled: false; reason: { code: "no_camera_source" | "no_camera_selected" | "no_pipeline_name" } };

function resolveDebugPreviewEligibility(
  steps: InteractiveStep[],
  currentIndex: number,
  pipelineName: string | null,
  nodeId: string,
): DebugPreviewEligibility {
  let sourceIndex = -1;
  for (let idx = currentIndex - 1; idx >= 0; idx -= 1) {
    if (steps[idx]?.operatorId === "camera.source") {
      sourceIndex = idx;
      break;
    }
  }
  if (sourceIndex < 0) return { enabled: false, reason: { code: "no_camera_source" } };
  const sourceConfig = parseInteractiveStepConfig(steps[sourceIndex]!);
  const sourceId = resolvePipelineStepSourceIdFromCameraSourceConfig(sourceConfig);
  if (!sourceId) return { enabled: false, reason: { code: "no_camera_selected" } };
  const safePipeline = String(pipelineName ?? "").trim();
  if (!safePipeline) return { enabled: false, reason: { code: "no_pipeline_name" } };

  return {
    enabled: true,
    key: {
      pipelineName: safePipeline,
      nodeId: String(nodeId || "").trim() || "node",
      sourceId,
      filename: "input.png",
    },
  };
}

export function DebugConfigCard({ config, pipelineName, steps, index, showAdvanced, onUpdateConfig }: DebugProps): React.ReactElement {
  const { t } = i18n.useI18n();
  const enabled = Boolean((config as any).enabled ?? true);
  const saveImages = Boolean((config as any).save_images ?? true);
  const printPayload = Boolean((config as any).print_payload ?? true);
  const printMetadata = Boolean((config as any).print_metadata ?? true);
  const printArtifacts = Boolean((config as any).print_artifacts ?? true);
  const maxImagesPerPacket = Number((config as any).max_images_per_packet ?? 4);
  const outputDir = textConfigValue((config as any).output_dir);
  const snapshotEnabled = (config as any).snapshot_enabled !== false;
  const snapshotIntervalRaw = Number((config as any).snapshot_interval_seconds ?? 10);
  const snapshotIntervalSeconds = Number.isFinite(snapshotIntervalRaw) ? Math.max(0, Math.min(3600, snapshotIntervalRaw)) : 10;

  const nodeId = String(steps[index]?.nodeId ?? "").trim();
  const previewEligibility = React.useMemo(
    () => resolveDebugPreviewEligibility(steps, index, pipelineName, nodeId),
    [steps, index, pipelineName, nodeId],
  );
  const [previewNonce, setPreviewNonce] = useState(0);
  const [previewDims, setPreviewDims] = useState<{ width: number; height: number } | null>(null);
  const [previewFailed, setPreviewFailed] = useState(false);
  const previewUrl = previewEligibility.enabled ? buildPipelineStepSnapshotUrl(previewEligibility.key, previewNonce) : null;

  return (
    <div className="pipelinesOperatorConfigCard">
      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.debug.enabled")}</span>
        <input type="checkbox" checked={enabled} onChange={(event) => onUpdateConfig((prev) => ({ ...prev, enabled: event.target.checked }))} />
      </label>
      <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.debug.hint")}</div>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.debug.save_images")}</span>
        <input type="checkbox" checked={saveImages} onChange={(event) => onUpdateConfig((prev) => ({ ...prev, save_images: event.target.checked }))} />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.debug.max_images_per_packet")}</span>
        <PipelinesNumberInput
          className="pipelinesInput"
          min={0}
          max={64}
          step={1}
          value={Number.isFinite(maxImagesPerPacket) ? maxImagesPerPacket : 4}
          onChange={(nextValue) => {
            onUpdateConfig((prev) => ({
              ...prev,
              max_images_per_packet: Math.max(0, Math.min(64, nextValue)),
            }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.debug.output_dir")}</span>
        <input
          className="pipelinesInput"
          type="text"
          value={outputDir}
          placeholder={t("core.ui.pipelines.panels.debug.output_dir_placeholder")}
          onChange={(event) => {
            const nextValue = String(event.target.value ?? "");
            onUpdateConfig((prev) => ({ ...prev, output_dir: nextValue }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.debug.print_payload")}</span>
        <input type="checkbox" checked={printPayload} onChange={(event) => onUpdateConfig((prev) => ({ ...prev, print_payload: event.target.checked }))} />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.debug.print_metadata")}</span>
        <input type="checkbox" checked={printMetadata} onChange={(event) => onUpdateConfig((prev) => ({ ...prev, print_metadata: event.target.checked }))} />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.debug.print_artifacts")}</span>
        <input type="checkbox" checked={printArtifacts} onChange={(event) => onUpdateConfig((prev) => ({ ...prev, print_artifacts: event.target.checked }))} />
      </label>

      <div className="sectionDivider" />
      <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.debug.preview_hint")}</div>

      {showAdvanced ? (
        <>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.debug.snapshot_enabled")}</span>
            <input
              type="checkbox"
              checked={Boolean(snapshotEnabled)}
              onChange={(event) => onUpdateConfig((prev) => ({ ...prev, snapshot_enabled: event.target.checked }))}
            />
          </label>

          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.debug.snapshot_interval_seconds")}</span>
            <PipelinesNumberInput
              className="pipelinesInput"
              min={0}
              max={3600}
              step={0.5}
              value={snapshotIntervalSeconds}
              onChange={(nextValue) => {
                const normalized = Number.isFinite(nextValue) ? Math.max(0, Math.min(3600, nextValue)) : 10;
                onUpdateConfig((prev) => ({ ...prev, snapshot_interval_seconds: normalized }));
              }}
            />
          </label>
          <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.debug.snapshot_interval_hint")}</div>
        </>
      ) : null}

      <div className="rowWrap" style={{ marginTop: 10, justifyContent: "space-between", alignItems: "center" }}>
        <button
          className="chipButton"
          type="button"
          disabled={!previewUrl}
          onClick={() => {
            setPreviewFailed(false);
            setPreviewDims(null);
            setPreviewNonce((prev) => prev + 1);
          }}
        >
          {t("core.ui.pipelines.panels.image_draw.refresh")}
        </button>

        {!previewEligibility.enabled ? (
          <div className="pipelinesStepHint" style={{ textAlign: "right" }}>
            {previewEligibility.reason.code === "no_camera_source"
              ? t("core.ui.pipelines.panels.image_draw.unavailable.no_source")
              : previewEligibility.reason.code === "no_camera_selected"
                ? t("core.ui.pipelines.panels.image_draw.unavailable.no_camera")
                : t("core.ui.pipelines.panels.image_draw.unavailable.no_pipeline")}
          </div>
        ) : null}
      </div>

      <div
        style={{
          marginTop: 10,
          borderRadius: 16,
          border: "1px solid var(--color-border-subtle)",
          background: "rgba(0,0,0,0.22)",
          overflow: "hidden",
          padding: 10,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          minHeight: 120,
        }}
      >
        {previewUrl && !previewFailed ? (
          <img
            src={previewUrl}
            alt={t("core.ui.pipelines.panels.image_draw.snapshot_alt")}
            style={{
              display: "block",
              maxWidth: "100%",
              maxHeight: 320,
              borderRadius: 14,
              border: "1px solid rgba(255,255,255,0.12)",
              userSelect: "none",
              WebkitUserSelect: "none",
            }}
            onLoad={(event) => {
              const img = event.currentTarget;
              const width = Number(img.naturalWidth || 0);
              const height = Number(img.naturalHeight || 0);
              if (width > 1 && height > 1) setPreviewDims({ width, height });
            }}
            onError={() => setPreviewFailed(true)}
            draggable={false}
          />
        ) : (
          <div className="pipelinesHint">{t("core.ui.pipelines.panels.image_draw.no_snapshot")}</div>
        )}
      </div>

      {previewDims ? (
        <div className="pipelinesHint">
          {t("core.ui.pipelines.panels.image_draw.snapshot_meta", { w: previewDims.width, h: previewDims.height, units: "px" })}
        </div>
      ) : null}
    </div>
  );
}

type StoreImagesProps = {
  config: Record<string, unknown>;
  pipelineName: string | null;
  nodeId: string;
  steps: InteractiveStep[];
  index: number;
  operatorsById: Record<string, PipelineOperatorDefinition>;
  showAdvanced: boolean;
  onUpdateConfig: UpdateConfig;
};

function defaultStoreLayerLabel(artifactName: string): string {
  const normalized = String(artifactName || "").trim() || "main";
  const lower = normalized.toLowerCase();
  if (normalized === "main") return "Original";
  if (lower.includes("crop") || lower.includes("recorte")) return "Recorte";
  if (lower.includes("debug")) return "Debug";
  return normalized;
}

export function StoreImagesConfigCard({
  config,
  pipelineName,
  nodeId,
  steps,
  index,
  operatorsById,
  showAdvanced,
  onUpdateConfig,
}: StoreImagesProps): React.ReactElement {
  const { t, locale } = i18n.useI18n();
  const formatRaw = String((config as any).format ?? "webp").trim().toLowerCase() || "webp";
  const format =
    formatRaw === "jpg" || formatRaw === "jpeg" ? "jpg" : formatRaw === "png" ? "png" : "webp";
  const jpegQualityRaw = Number((config as any).jpeg_quality ?? 85);
  const jpegQuality = Number.isFinite(jpegQualityRaw) ? Math.max(1, Math.min(100, jpegQualityRaw)) : 85;
  const artifactName = textConfigValue((config as any).input_artifact_name, "main").trim() || "main";
  const layerLabel = textConfigValue((config as any).layer_label, defaultStoreLayerLabel(artifactName)).trim() || defaultStoreLayerLabel(artifactName);
  const maxLayerBytesRaw = Number((config as any).max_bytes_per_layer ?? 0);
  const maxFilesRaw = Number((config as any).max_files_per_layer ?? 0);
  const maxLayerGiB = bytesToGiBValue(Number.isFinite(maxLayerBytesRaw) ? maxLayerBytesRaw : 0);
  const maxFiles = Number.isFinite(maxFilesRaw) ? Math.max(0, Math.round(maxFilesRaw)) : 0;
  const upstreamContext = useMemo(
    () => buildFilterExpressionUpstreamContext(steps, index, operatorsById),
    [index, operatorsById, steps],
  );
  const artifactOptions = useMemo(() => {
    const defaults = buildPacketArtifactSuggestions(t);
    const byValue = new Map(defaults.map((option) => [String(option.value || "").trim(), option] as const));
    const out: SelectOption[] = [];
    const seen = new Set<string>();
    for (const rawValue of [
      artifactName,
      ...upstreamContext.artifactNames,
      ...defaults.map((option) => option.value),
    ]) {
      const value = String(rawValue || "").trim();
      if (!value || seen.has(value)) continue;
      seen.add(value);
      out.push(byValue.get(value) ?? { value, label: value });
    }
    return out;
  }, [artifactName, t, upstreamContext.artifactNames]);
  const selectedArtifactOption = artifactOptions.find((option) => option.value === artifactName) ?? {
    value: artifactName,
    label: artifactName,
  };
  const [storage, setStorage] = useState<PipelineStorageSummary | null>(null);
  const [storageLoading, setStorageLoading] = useState(false);
  const [storageError, setStorageError] = useState<string | null>(null);
  const [storageRefreshNonce, setStorageRefreshNonce] = useState(0);

  useEffect(() => {
    if (!pipelineName) {
      setStorage(null);
      setStorageLoading(false);
      setStorageError(null);
      return;
    }
    const controller = new AbortController();
    setStorageLoading(true);
    setStorageError(null);
    void loadCachedPipelineStorage(pipelineName, {
      force: storageRefreshNonce > 0,
      signal: controller.signal,
    })
      .then((summary) => {
        if (controller.signal.aborted) return;
        setStorage(summary);
      })
      .catch((err: any) => {
        if (controller.signal.aborted) return;
        setStorage(null);
        setStorageError(String(err?.message ?? err));
      })
      .finally(() => {
        if (controller.signal.aborted) return;
        setStorageLoading(false);
      });
    return () => controller.abort();
  }, [pipelineName, storageRefreshNonce]);

  const storageLayer = useMemo(
    () => findStorageLayerForNode(storage, nodeId, layerLabel),
    [layerLabel, nodeId, storage],
  );

  const dropDataRaw = (config as any).drop_data_after_store;
  const dropDataAfterStore = dropDataRaw === undefined || dropDataRaw === null ? true : Boolean(dropDataRaw);

  return (
    <div className="pipelinesOperatorConfigCard">
      <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.store_images.hint")}</div>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.store_images.input_artifact", {}, "Image")}</span>
        <CreatableSelect<SelectOption, false>
          formatCreateLabel={(value) => t("core.ui.pipelines.select.create", { value })}
          noOptionsMessage={() => t("core.ui.pipelines.select.no_options")}
          loadingMessage={() => t("core.ui.pipelines.select.loading")}
          styles={pipelinesReactSelectStyles}
          options={artifactOptions}
          value={selectedArtifactOption}
          placeholder={t("core.ui.pipelines.panels.store_images.input_artifact_placeholder", {}, "main")}
          onChange={(value: SingleValue<SelectOption>) => {
            const nextValue = String(value?.value || "main").trim() || "main";
            onUpdateConfig((prev) => ({ ...prev, input_artifact_name: nextValue }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.store_images.layer_label", {}, "Layer")}</span>
        <input
          className="pipelinesInput"
          type="text"
          value={layerLabel}
          placeholder={defaultStoreLayerLabel(artifactName)}
          onChange={(event) => {
            const nextValue = String(event.target.value ?? "");
            onUpdateConfig((prev) => ({ ...prev, layer_label: nextValue }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.store_images.format")}</span>
        <select
          className="pipelinesSelect"
          value={format}
          onChange={(event) => {
            const nextValue = String(event.target.value || "webp").trim().toLowerCase();
            const nextFormat = nextValue === "jpg" ? "jpg" : nextValue === "png" ? "png" : "webp";
            onUpdateConfig((prev) => ({ ...prev, format: nextFormat }));
          }}
        >
          <option value="webp">WebP</option>
          <option value="png">PNG</option>
          <option value="jpg">JPG</option>
        </select>
      </label>

      {format === "jpg" || format === "webp" ? (
        <label className="pipelinesLabel">
          <span>{t("core.ui.pipelines.panels.store_images.jpeg_quality")}</span>
          <PipelinesNumberInput
            className="pipelinesInput"
            min={1}
            max={100}
            step={1}
            value={jpegQuality}
            onChange={(nextValue) => {
              const normalized = Number.isFinite(nextValue) ? Math.max(1, Math.min(100, nextValue)) : 85;
              onUpdateConfig((prev) => ({ ...prev, jpeg_quality: normalized }));
            }}
          />
        </label>
      ) : null}

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.store_images.drop_data_after_store")}</span>
        <input
          type="checkbox"
          checked={dropDataAfterStore}
          onChange={(event) =>
            onUpdateConfig((prev) => {
              const next = { ...prev };
              (next as any).drop_data_after_store = event.target.checked;
              return next;
            })
          }
        />
      </label>
      <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.store_images.drop_data_after_store_hint")}</div>

      <div className="pipelinesStorageInlinePanel">
        <div className="pipelinesStorageInlineHeader">
          <span>{t("core.ui.pipelines.panels.store_images.layer_stats", {}, "Layer usage")}</span>
          <button
            className="iconButton"
            type="button"
            onClick={() => setStorageRefreshNonce((prev) => prev + 1)}
            title={t("core.actions.refresh", {}, "Refresh")}
          >
            <i className="fa-solid fa-rotate" aria-hidden="true" />
          </button>
        </div>
        {storageLoading ? (
          <div className="pipelinesStepHint">{t("core.ui.loading")}</div>
        ) : storageError ? (
          <div className="pipelinesStorageNotice isDanger">{storageError}</div>
        ) : storageLayer ? (
          <div className="pipelinesStorageMetricsGrid">
            <div>
              <span>{t("core.ui.pipelines.panels.store_images.used", {}, "Used")}</span>
              <strong>{formatStorageBytes(storageLayer.used_bytes)}</strong>
            </div>
            <div>
              <span>{t("core.ui.pipelines.panels.store_images.files", {}, "Files")}</span>
              <strong>{storageLayer.file_count}</strong>
            </div>
            <div>
              <span>{t("core.ui.pipelines.panels.store_images.avg_file", {}, "Average")}</span>
              <strong>{formatStorageBytes(storageLayer.avg_file_bytes)}</strong>
            </div>
            <div>
              <span>{t("core.ui.pipelines.panels.store_images.last_saved", {}, "Last")}</span>
              <strong>{formatStorageTime(storageLayer.newest_at, locale) || "-"}</strong>
            </div>
            <div>
              <span>{t("core.ui.pipelines.panels.store_images.cleanup_state", {}, "Retention")}</span>
              <strong>
                {storageLayer.over_limit
                  ? t("core.ui.pipelines.storage.over_limit_short", {}, "Over limit")
                  : t("core.ui.pipelines.storage.ok", {}, "OK")}
              </strong>
            </div>
          </div>
        ) : (
          <div className="pipelinesStepHint">{t("core.ui.pipelines.storage.empty", {}, "No stored files yet.")}</div>
        )}
      </div>

      {showAdvanced ? (
        <>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.store_images.max_bytes_per_layer_gib", {}, "Layer budget (GiB)")}</span>
            <PipelinesNumberInput
              className="pipelinesInput"
              min={0}
              max={4096}
              step={0.25}
              value={maxLayerGiB}
              onChange={(nextValue) => {
                const nextBytes = giBToBytes(nextValue);
                onUpdateConfig((prev) => {
                  const next = { ...prev };
                  if (nextBytes) (next as any).max_bytes_per_layer = nextBytes;
                  else delete (next as any).max_bytes_per_layer;
                  return next;
                });
              }}
            />
          </label>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.store_images.max_files_per_layer", {}, "Layer file limit")}</span>
            <PipelinesNumberInput
              className="pipelinesInput"
              min={0}
              max={1_000_000}
              step={1}
              value={maxFiles}
              onChange={(nextValue) => {
                const normalized = Number.isFinite(nextValue) ? Math.max(0, Math.round(nextValue)) : 0;
                onUpdateConfig((prev) => {
                  const next = { ...prev };
                  if (normalized > 0) (next as any).max_files_per_layer = normalized;
                  else delete (next as any).max_files_per_layer;
                  return next;
                });
              }}
            />
          </label>
        </>
      ) : null}
    </div>
  );
}

type NotifyProps = {
  config: Record<string, unknown>;
  showAdvanced: boolean;
  onUpdateConfig: UpdateConfig;
};

export function NotifyConfigCard({ config, showAdvanced, onUpdateConfig }: NotifyProps): React.ReactElement {
  const { t } = i18n.useI18n();
  const title = textConfigValue((config as any).title);
  const description = textConfigValue((config as any).description);
  const priority = String((config as any).priority ?? "medium").trim().toLowerCase() || "medium";
  const realtime = Boolean((config as any).realtime ?? true);
  const updateIntervalSecondsRaw = Number((config as any).update_interval_seconds ?? 1.0);
  const updateIntervalSeconds = Number.isFinite(updateIntervalSecondsRaw) ? Math.max(0, Math.min(60, updateIntervalSecondsRaw)) : 1.0;
  const notificationType = textConfigValue((config as any).notification_type, "pipelines.event");
  const storedImagePolicy = textConfigValue(config.stored_image_policy, "legacy");
  const dedupeKeyTemplate = textConfigValue((config as any).dedupe_key_template, "{{subject.id}}");
  const payloadPaths = Array.isArray(config.include_payload_paths)
    ? config.include_payload_paths.filter((value): value is string => typeof value === "string")
    : [];
  const historyPaths = Array.isArray(config.historical_evidence_paths)
    ? config.historical_evidence_paths.filter((value): value is string => typeof value === "string") : [];
  const storesCoordinates = (path: string) => path === "vision.poses" || path.startsWith("vision.poses.");
  const parentSelected = payloadPaths.includes("vision") || historyPaths.includes("vision");
  const recordsJoints = parentSelected || [...payloadPaths, ...historyPaths].some(storesCoordinates);
  const payloadPathOptions = payloadPaths.map((value) => ({ value, label: value }));

  return (
    <div className="pipelinesOperatorConfigCard">
      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.notify.title_template")}</span>
        <input
          className="pipelinesInput"
          type="text"
          value={title}
          placeholder={t("core.ui.pipelines.panels.notify.title_placeholder", { subject_category: "{{subject.category}}" })}
          onChange={(event) => {
            const nextValue = String(event.target.value ?? "");
            onUpdateConfig((prev) => ({ ...prev, title: nextValue }));
          }}
        />
      </label>
      <div className="pipelinesStepHint">
        {t("core.ui.pipelines.panels.notify.template_hint_prefix")} <code>{"{{subject.category}}"}</code>, <code>{"{{area_label}}"}</code>,{" "}
        <code>{"{{pose_label}}"}</code>.
      </div>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.notify.description_template")}</span>
        <input
          className="pipelinesInput"
          type="text"
          value={description}
          placeholder={t("core.ui.pipelines.panels.notify.description_placeholder")}
          onChange={(event) => {
            const nextValue = String(event.target.value ?? "");
            onUpdateConfig((prev) => ({ ...prev, description: nextValue }));
          }}
        />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.notify.priority")}</span>
        <select
          className="pipelinesSelect"
          value={priority}
          onChange={(event) => {
            const nextPriority = String(event.target.value || "medium").trim().toLowerCase();
            onUpdateConfig((prev) => ({ ...prev, priority: nextPriority }));
          }}
        >
          <option value="silent">{t("core.ui.pipelines.panels.notify.priority.silent")}</option>
          <option value="low">{t("core.ui.pipelines.panels.notify.priority.low")}</option>
          <option value="medium">{t("core.ui.pipelines.panels.notify.priority.medium")}</option>
          <option value="high">{t("core.ui.pipelines.panels.notify.priority.high")}</option>
        </select>
      </label>
      {priority === "silent" ? (
        <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.notify.priority.silent_hint")}</div>
      ) : null}

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.notify.realtime")}</span>
        <input type="checkbox" checked={realtime} onChange={(event) => onUpdateConfig((prev) => ({ ...prev, realtime: event.target.checked,
          ...(!event.target.checked ? { include_ephemeral_image: false } : {}),
        }))} />
      </label>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.notify.ephemeral_image")}</span>
        <input type="checkbox" disabled={!realtime} checked={realtime && config.include_ephemeral_image === true}
          aria-label={t("core.ui.pipelines.panels.notify.ephemeral_image")}
          onChange={(event) => { if (realtime) onUpdateConfig((prev) => ({ ...prev, include_ephemeral_image: event.target.checked })); }} />
      </label>
      <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.notify.ephemeral_image_hint")}</div>
      {notificationType === "com.toposync.cameras.human_observation" && <>
        <label className="pipelinesLabel">
          <span>{t("core.ui.pipelines.human_motion.store_joints")}</span>
          <input type="checkbox" checked={recordsJoints}
            disabled={parentSelected || (!recordsJoints && payloadPaths.length >= 16)}
            onChange={event => {
              const paths = payloadPaths.filter(path => !storesCoordinates(path));
              if (event.target.checked) paths.push("vision.poses");
              onUpdateConfig(prev => ({ ...prev, include_payload_paths: paths,
                historical_evidence_paths: historyPaths.filter(path => !storesCoordinates(path)) }));
            }} />
        </label>
        <div className="pipelinesStepHint">{t(parentSelected
          ? "core.ui.pipelines.human_motion.store_parent" : "core.ui.pipelines.human_motion.store_hint")}</div>
      </>}

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.notify.update_interval_seconds")}</span>
        <PipelinesNumberInput
          className="pipelinesInput"
          min={0}
          max={60}
          step={0.1}
          value={Number.isFinite(updateIntervalSeconds) ? updateIntervalSeconds : 1.0}
          onChange={(nextValue) => {
            onUpdateConfig((prev) => ({
              ...prev,
              update_interval_seconds: Math.max(0, Math.min(60, nextValue)),
            }));
          }}
        />
      </label>
      <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.notify.update_interval_hint")}</div>

      {showAdvanced ? (
        <>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.notify.stored_image_policy")}</span>
            <select
              className="pipelinesSelect"
              value={storedImagePolicy}
              onChange={(event) => {
                const policy = event.target.value;
                onUpdateConfig((prev) => ({ ...prev, stored_image_policy: policy }));
              }}
            >
              <option value="legacy">{t("core.ui.pipelines.panels.notify.stored_image_policy.legacy")}</option>
              <option value="latest_for_input">{t("core.ui.pipelines.panels.notify.stored_image_policy.latest_for_input")}</option>
            </select>
          </label>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.store_images.input_artifact")}</span>
            <input
              className="pipelinesInput"
              type="text"
              value={textConfigValue(config.input_artifact_name)}
              placeholder={t("core.ui.pipelines.panels.store_images.input_artifact_placeholder", {}, "main")}
              onChange={(event) => {
                const name = event.target.value;
                onUpdateConfig((prev) => ({ ...prev, input_artifact_name: name }));
              }}
            />
          </label>
          {storedImagePolicy === "latest_for_input" && (
            <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.notify.stored_image_policy.hint")}</div>
          )}
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.notify.notification_type")}</span>
            <input
              className="pipelinesInput"
              type="text"
              value={notificationType}
              placeholder="pipelines.event"
              onChange={(event) => {
                const nextType = String(event.target.value ?? "");
                onUpdateConfig((prev) => ({ ...prev, notification_type: nextType }));
              }}
            />
          </label>

          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.notify.payload_paths")}</span>
            <CreatableSelect<SelectOption, true>
              noOptionsMessage={() => t("core.ui.pipelines.select.no_options")}
              loadingMessage={() => t("core.ui.pipelines.select.loading")}
              isMulti
              aria-label={t("core.ui.pipelines.panels.notify.payload_paths")}
              styles={pipelinesReactSelectStyles}
              value={payloadPathOptions}
              options={payloadPathOptions}
              placeholder={t("core.ui.pipelines.panels.notify.payload_paths_placeholder")}
              formatCreateLabel={(value) => t("core.ui.pipelines.panels.notify.payload_paths_add", { path: value })}
              isValidNewOption={(value) => payloadPaths.length < 16 && value.length <= 256
                && /^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$/.test(value)
                && !payloadPaths.includes(value)}
              onChange={(value: MultiValue<SelectOption>) => onUpdateConfig((prev) => ({
                ...prev, include_payload_paths: value.map((item) => item.value),
              }))}
            />
          </label>
          <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.notify.payload_paths_hint")}</div>

          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.notify.dedupe_by_occurrence")}</span>
            <input
              type="checkbox"
              checked={Boolean(config.dedupe_by_occurrence)}
              onChange={(event) => onUpdateConfig((prev) => ({ ...prev, dedupe_by_occurrence: event.target.checked }))}
            />
          </label>
          <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.notify.dedupe_by_occurrence_hint")}</div>

          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.notify.dedupe_key_template")}</span>
            <input
              className="pipelinesInput"
              type="text"
              value={dedupeKeyTemplate}
              placeholder={t("core.ui.pipelines.panels.notify.dedupe_key_placeholder")}
              onChange={(event) => {
                const nextValue = String(event.target.value ?? "");
                onUpdateConfig((prev) => ({ ...prev, dedupe_key_template: nextValue }));
              }}
            />
          </label>
          <div className="pipelinesStepHint">
            {t("core.ui.pipelines.panels.notify.dedupe_key_hint_prefix")} <code>{"{{subject.id}}"}</code>, <code>{"{{event_code}}"}</code>,{" "}
            <code>{"{{camera_id}}"}</code>, <code>{"{{subject.category}}"}</code>.
          </div>
        </>
      ) : null}
    </div>
  );
}
