import React, { useState } from "react";
import { getToposyncBasePath, type CompositionElement, type FirstStepsContext, type FirstStepsProvider, type SettingsPanel } from "@toposync/plugin-api";
import { i18n } from "../util/i18n";
import { documentationUrl } from "../util/documentation";
import { navigate } from "./router";
import "./firstSteps.css";

type Progress = {
  compositionId: string;
  areaId?: string;
  cameraId?: string;
  sourceId?: string;
  elementId?: string;
};
type SetupStage = "area" | "camera" | "position" | "mapping";
type Placement = NonNullable<ReturnType<FirstStepsProvider["placement"]>>;

export type GuidedEditor = {
  provider: FirstStepsProvider;
  stage: "area" | "position" | "mapping";
  placement?: Placement;
  cameraId?: string;
  area?: CompositionElement;
  complete: (elementId: string) => Promise<void>;
};

export type GuidedSettings = {
  start?: () => void;
  panelId: string;
  context?: FirstStepsContext;
  areaPreview?: React.ReactNode;
};

function restore(key: string): Progress | undefined {
  try {
    const data = JSON.parse(sessionStorage.getItem(key) || "null");
    if (!data || typeof data.compositionId !== "string") return;
    const id = (value: unknown) => typeof value === "string" ? value : undefined;
    return { compositionId: data.compositionId, areaId: id(data.areaId), cameraId: id(data.cameraId),
      sourceId: id(data.sourceId), elementId: id(data.elementId) };
  } catch { return undefined; }
}

export function useFirstSteps(options: {
  userId?: string;
  panel?: SettingsPanel;
  tools: string[];
  settings: Record<string, unknown>;
  compositionId: string;
  elements: CompositionElement[];
  isNew: boolean;
  openEditor: (elementId?: string, action?: string) => void;
  save: () => Promise<void>;
  leaveEditor: () => void;
}) {
  const { t, locale } = i18n.useI18n();
  const { userId, panel, compositionId, elements, tools } = options;
  const provider = panel?.firstSteps;
  const key = "toposync.firstSteps:" + getToposyncBasePath() + ":" + userId;
  const [saved, setSaved] = useState(() => restore(key));
  const [dismissed, setDismissed] = useState(false);
  const [stage, setStage] = useState<SetupStage | undefined>();
  const [error, setError] = useState("");
  if (!userId || !provider || !panel) return {};
  const ready = tools.includes(provider.areaTool) && tools.includes(provider.placementTool);
  const progress = saved?.compositionId === compositionId ? saved : undefined;
  const area = elements.find(item => item.id === progress?.areaId && item.type === provider.areaType);
  const cameraId = progress?.cameraId;
  const sourceId = progress?.sourceId;
  const placement = cameraId && sourceId ? provider.placement(options.settings, cameraId, sourceId) : null;
  const placed = elements.find(el => el.id === progress?.elementId && cameraId && provider.matches(el, cameraId));
  const remember = (next?: Progress) => {
    setSaved(next);
    try {
      if (next) sessionStorage.setItem(key, JSON.stringify(next));
      else sessionStorage.removeItem(key);
    } catch { /* The in-memory journey also works with session storage disabled. */ }
  };
  const cameraSettings = (next: Progress, mapping = false) => {
    remember(next);
    setStage(mapping ? "mapping" : "camera");
    setError("");
    options.leaveEditor();
    const parameters = new URLSearchParams({ panel: panel.id, guided: "1" });
    if (mapping && next.cameraId && next.sourceId && next.elementId) {
      parameters.set("camera_id", next.cameraId);
      parameters.set("source_id", next.sourceId);
      parameters.set("return_composition_id", compositionId);
      parameters.set("return_element_id", next.elementId);
    }
    navigate("/settings?" + parameters);
    window.dispatchEvent(new CustomEvent("toposync:open-settings-panel", { detail: { panelId: panel.id } }));
  };
  const start = () => {
    setDismissed(false);
    setError("");
    if (area && progress) {
      if (placement && placed) {
        setStage("mapping");
        options.openEditor(placed.id, provider.mappingAction);
      } else cameraSettings(progress);
      return;
    }
    remember({ compositionId });
    setStage("area");
    options.openEditor();
  };
  const main = (!dismissed && ((options.isNew && !provider.hasDevices(options.settings)) || progress)) ? (
    <section className="firstStepsWelcome" aria-labelledby="firstStepsTitle">
      <div className="card">
        <h1 id="firstStepsTitle">{t("core.ui.first_steps.title")}</h1>
        <p>{t("core.ui.first_steps.intro")}</p>
        <p className="firstStepsHint">
          {!ready ? t("core.ui.first_steps.extensions") : progress
            ? t("core.ui.first_steps.resume_hint")
            : t("core.ui.first_steps.room_hint", { dismiss: t("core.ui.first_steps.dismiss") })}
          <a href={documentationUrl(locale, "firstSteps")} target="_blank" rel="noopener noreferrer">
            {t("core.ui.first_steps.guide")}
          </a>
        </p>
        <div className="row">
          {ready && <button type="button" className="primaryButton" onClick={start}>
            {t(progress ? "core.ui.first_steps.resume" : "core.ui.first_steps.start")}
          </button>}
          <button type="button" className="chipButton" onClick={() => setDismissed(true)}>{t("core.ui.first_steps.dismiss")}</button>
        </div>
      </div>
    </section>
  ) : null;
  const params = new URLSearchParams(window.location.search);
  const inPanel = params.get("guided") === "1" && params.get("panel") === panel.id;
  const settings: GuidedSettings = {
    start: ready ? start : undefined, panelId: panel.id,
    areaPreview: area && placed && params.get("automatic_camera") === cameraId && params.get("automatic_source") === sourceId
      && params.get("automatic_target") === "area:" + compositionId + ":" + area.id
      ? <AreaPreview area={area} placed={placed} /> : undefined,
    context: inPanel && !params.has("return_element_id") && area ? {
      areaName: area.name, cameraId, sourceId,
      onVideoConfirmed: (id, source) => {
        const verified = provider.placement(options.settings, id, source);
        if (!verified) {
          setError("core.ui.first_steps.check_video");
          return;
        }
        const existing = elements.find(el => provider.matches(el, id));
        const next = { compositionId, areaId: area.id, cameraId: id, sourceId: source, elementId: existing?.id };
        if (existing) { cameraSettings(next, true); return; }
        remember(next);
        setStage("position");
        options.openEditor();
      },
    } : undefined,
  };
  // A settings-to-editor return can follow a reload. Reconstruct only from verified, persisted IDs.
  const editorStage = stage ?? (placed && placement && area ? "mapping" : undefined);
  const editor: GuidedEditor | undefined = editorStage && editorStage !== "camera" && progress && ready
    && (editorStage === "area" || (area && placement)) ? {
    provider, stage: editorStage, area, placement: placement ?? undefined, cameraId,
    async complete(elementId) {
      const element = elements.find(item => item.id === elementId);
      if (!element) return;
      if (editorStage === "area") {
        if (element.type !== provider.areaType || !element.name.trim()) return;
        await options.save();
        cameraSettings({ compositionId, areaId: elementId });
        return;
      }
      if (!area || !sourceId || !cameraId || !provider.matches(element, cameraId)) throw new Error("selection_changed");
      await options.save();
      if (editorStage === "position") {
        cameraSettings({ ...progress, elementId }, true);
        return;
      }
      if (provider.mappingSource(element) !== sourceId) {
        throw new Error(t("core.ui.first_steps.check_mapping"));
      }
      options.leaveEditor();
      setStage(undefined);
      const query = new URLSearchParams({ panel: "__automatic__", automatic_target: "area:" + compositionId + ":" + area.id,
        automatic_camera: cameraId, automatic_source: sourceId });
      navigate("/settings?" + query);
    },
  } : undefined;
  return {
    main, editor, settings, error: error ? t(error) : "",
    exit: () => { setStage(undefined); setError(""); },
    finish: () => { setStage(undefined); setDismissed(true); remember(); },
  };
}

function AreaPreview({ area, placed }: {area: CompositionElement; placed: CompositionElement}) {
  const { t } = i18n.useI18n();
  const vertices = Array.isArray(area.props.vertices) ? area.props.vertices.filter(point =>
    Number.isFinite(point?.x) && Number.isFinite(point?.z)) : [];
  if (vertices.length < 3) return null;
  const all = [...vertices, placed.position];
  const x = all.map(p => p.x), y = all.map(p => p.z);
  const minX = Math.min(...x), minY = Math.min(...y);
  const w = Math.max(...x) - minX, h = Math.max(...y) - minY;
  const unit = Math.max(1, w, h) / 25;
  return <figure className="firstStepsPreview">
    <svg aria-hidden="true" viewBox={[minX-2*unit, minY-2*unit, w+4*unit, h+4*unit].join(" ")}>
      <polygon points={vertices.map(p => [p.x,p.z].join(",")).join(" ")} fill="var(--accent)" fillOpacity=".2" stroke="var(--accent)" strokeWidth={unit/3} />
      <circle cx={placed.position.x} cy={placed.position.z} r={unit} fill="var(--text)" />
    </svg>
    <figcaption>{area.name} · {t("core.ui.first_steps.camera_dot")}</figcaption>
  </figure>;
}
