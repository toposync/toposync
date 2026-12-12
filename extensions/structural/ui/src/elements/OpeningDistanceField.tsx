import React, { useId, useState } from "react";
import type { HostI18n } from "@toposync/plugin-api";
import { openingDistanceForInput, parseOpeningDistance } from "../wallOpenings";

type Props = {
  label: string; value: number; min: number; max: number; hint?: string;
  onCommit: (metres: number) => void; i18n: HostI18n;
};

export function OpeningDistanceField({ label, value, min, max, hint, onCommit, i18n }: Props) {
  const { t, locale } = i18n.useI18n();
  const id = useId();
  const [draft, setDraft] = useState<string | null>(null);
  const [attempted, setAttempted] = useState(false);
  const format = (metres: number) => openingDistanceForInput(metres).toLocaleString(locale, {
    useGrouping: false, maximumSignificantDigits: 15,
  });
  const invalid = attempted && draft !== null && parseOpeningDistance(draft, min, max) === null;

  function commit() {
    if (draft === null) return;
    const next = parseOpeningDistance(draft, min, max);
    if (next === null) { setAttempted(true); return; }
    if (next !== value && next !== openingDistanceForInput(value)) onCommit(next);
    setDraft(null);
    setAttempted(false);
  }

  return <div className="field">
    <label className="label" htmlFor={id}>{label}</label>
    <input id={id} className="input" type="text" inputMode="decimal"
      value={draft ?? format(value)} aria-invalid={invalid || undefined}
      aria-describedby={id + (invalid ? "-error" : "-hint")}
      onChange={event => setDraft(event.target.value)} onBlur={commit}
      onKeyDown={event => {
        if (event.key === "Enter") {
          event.preventDefault(); event.currentTarget.blur();
        } else if (event.key === "Escape" && draft !== null) {
          event.stopPropagation(); setDraft(null); setAttempted(false);
        }
      }} />
    <div style={{ display: "grid" }}>
      <span id={id + "-hint"} className="cardMeta" style={{ gridArea: "1 / 1", visibility: invalid ? "hidden" : "visible" }}>
        {hint || t("ext.structural.editor.opening_width_range", { min: format(min), max: format(max) })}
      </span>
      <span id={id + "-error"} className="cardMeta" role="alert" style={{ gridArea: "1 / 1", color: "var(--color-danger)", visibility: invalid ? "visible" : "hidden" }}>
        {t("ext.structural.editor.opening_measurement_error", { min: format(min), max: format(max) })}
      </span>
    </div>
  </div>;
}
