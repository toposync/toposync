import React, { useId } from "react";
import { useManualPanel } from "./ManualPanel";
import { PipelinesNumberInput } from "./PipelinesNumberInput";

export const prefix = "core.ui.pipelines.panels.human_motion.";

export function NumberField({ label, value, minimum, maximum, step = .05, onChange }: {
  label: string; value: number; minimum: number; maximum: number; step?: number; onChange: (value: number) => void;
}): React.ReactElement {
  const id = useId();
  const { t } = useManualPanel().i18n.useI18n();
  const invalid = !Number.isFinite(value) || value < minimum || value > maximum;
  return <label className="pipelinesLabel" htmlFor={id}>
    <span>{label}</span>
    <PipelinesNumberInput className="pipelinesInput" id={id} value={value} min={minimum} max={maximum} step={step}
      aria-invalid={invalid} aria-describedby={invalid ? `${id}-error` : undefined} onChange={onChange} />
    {invalid && <span id={`${id}-error`} className="pipelinesInlineError">{t(`${prefix}range`, { minimum, maximum })}</span>}
  </label>;
}
