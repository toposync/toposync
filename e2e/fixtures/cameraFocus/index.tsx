import React from "react";
import { createRoot } from "react-dom/client";
import { CameraFlowsSection } from "../../../extensions/cameras/ui/src/settings/CameraFlowsSection";
import { camerasTranslations } from "../../../extensions/cameras/ui/src/translations";
import "../../../frontend/src/ui/styles/tokens.base.css";
import "../../../frontend/src/ui/styles.css";

const camera = { id: "fixture", name: "Fixture", control: { type: "none" }, sources: [
  { id: "main", kind: "video", enabled: true, origin: { has_ptz: true } },
  { id: "fixed", kind: "video", enabled: true, origin: { has_ptz: false } },
] };
const locale = localStorage.getItem("toposync.locale") || "en";
const t = (key, _, fallback) => camerasTranslations[locale][key] || fallback || key;
const i18n = { useI18n: () => ({ locale, t }) };
const root = createRoot(document.getElementById("root")!);
const ignore = () => {};
const props = {
  camera, cameras: [camera], persisted: true, activeSourceId: "main", i18n, processingServers: [],
  cameraContexts: { camera_id: camera.id, compositions: [
    { id: "yard", areas: [], camera_elements: [{ mapping: { live_mapping: true, live_source_ids: ["main", "fixed"] } }] },
  ] }, onReload: ignore, onOpenSection: ignore,
};
window.catalog = (presets, error = null) => {
  const list = { camera_id: camera.id, pipelines: [], ptz_attention_presets: presets };
  root.render(<CameraFlowsSection {...props} cameraPipelines={list} cameraPipelinesError={error} />);
};
window.catalog(["presence_area"]);
