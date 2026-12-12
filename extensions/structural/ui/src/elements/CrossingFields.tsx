import React from "react";
import type { CompositionElement, CompositionElementPatch, HostI18n } from "@toposync/plugin-api";

import { DEFAULT_DRAWING_TOLERANCE_M, MAX_DRAWING_TOLERANCE_M } from "../constants";

export function ToleranceField({ value, inherited = DEFAULT_DRAWING_TOLERANCE_M, onChange, i18n }: {
  value: unknown; inherited?: number; onChange: (value: number | null) => void; i18n: HostI18n;
}): React.ReactElement {
  const { t } = i18n.useI18n();
  const saved = typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : "";
  return <label className="field">
    <span className="label">{t("ext.structural.crossing.tolerance")}</span>
    <input className="input" type="number" min={0} max={MAX_DRAWING_TOLERANCE_M} step="any" key={String(saved)}
      defaultValue={saved} placeholder={t("ext.structural.crossing.default", { value: inherited })}
      onBlur={event => {
        const input = event.currentTarget;
        if (!input.reportValidity()) return;
        const next = input.value === "" ? null : input.valueAsNumber;
        if ((next ?? "") !== saved && (next === null || (Number.isFinite(next) && next >= 0))) onChange(next);
      }}
      onKeyDown={event => { if (event.key === "Enter") event.currentTarget.blur(); }}
    />
  </label>;
}

export function CrossingFields({ element, update, i18n }: {
  element: CompositionElement; update: (patch: CompositionElementPatch) => void; i18n: HostI18n;
}): React.ReactElement {
  const { t } = i18n.useI18n();
  return <>
    <label className="field">
      <span className="label">{t("core.element_editor.name")}</span>
      <input className="input" value={element.name} onChange={event => update({ name: event.target.value })} />
    </label>
    <label className="checkboxRow">
      <input type="checkbox" checked={element.props.crossing_automatic !== false}
        onChange={event => update({ props: { crossing_automatic: event.target.checked } })} />
      <span>{t("ext.structural.crossing.automatic")}</span>
    </label>
    <ToleranceField i18n={i18n} value={element.props.drawing_tolerance_m}
      onChange={value => update({ props: { drawing_tolerance_m: value } })} />
  </>;
}
