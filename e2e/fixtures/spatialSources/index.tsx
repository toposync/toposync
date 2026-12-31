import React from "react";
import { createRoot } from "react-dom/client";
import * as THREE from "three";
import { SpatialVideoView } from "../../../extensions/spatial_video/ui/src/SpatialVideoView";
import { SpatialVideo3DView } from "../../../extensions/spatial_video/ui/src/SpatialVideo3DView";
import { StreamTextureSource } from "../../../extensions/spatial_video/ui/src/streamTexture";
import { spatialVideoTranslations } from "../../../extensions/spatial_video/ui/src/translations";

const events = window.events = [];
// Substitute only the decoder. The actual subscription, texture lifecycle, scene and PTZ polling run.
StreamTextureSource.prototype.startMse = async function () {
  const source = this.candidate.cameraSourceId;
  events.push("start:" + source + ":" + this.candidate.controlPointSets.map(item => item.id).join(","));
  const texture = new THREE.DataTexture(new Uint8Array([255, 100, 30, 255]), 1, 1);
  texture.needsUpdate = true;
  texture.addEventListener("dispose", () => events.push("dispose:" + source + ":" + this.listeners.size));
  this.texture = texture;
  this.setSnapshot({ status: "playing", transport: "mse", texture });
};
const i18n = {
  t: (key, params = {}) => (spatialVideoTranslations.en[key] || key).replace("{{name}}", params.name || ""),
  useI18n: () => i18n,
};
const calibration = (id, role, pan, x) => ({
  id, stream_scope: { compatible_roles: [role], compatible_source_ids: [id] }, pose_reference: { pan, tilt: 0 },
  projection_model: {
    image_region: { top_left: { x: 0, y: 0 }, bottom_right: { x: 1, y: 1 } },
    world_quad: {
      top_left: { x, z: 0 }, top_right: { x: x + 2, z: 0 },
      bottom_left: { x, z: 2 }, bottom_right: { x: x + 2, z: 2 },
    },
  },
});
const a = calibration("a", "sub", 0, 0);
const b = calibration("b", "main", 0.5, 12);
const camera = { id: "fixture", type: "camera", name: "Gate",
  position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 } };
const options = { i18n, compositionName: "Test", elementTypesById: { camera: { getCaptureCameraId: element => element.props.camera_id } }, viewSettings: { wallHeight: 3, wallHeightPreset: "high" } };
const root = createRoot(document.getElementById("root")!);
const View = localStorage.getItem("dimension") === "3" ? SpatialVideo3DView : SpatialVideoView;
const segments = [
  [{ x: -3, z: -3 }, { x: -2, z: -2 }],
  [{ x: -1, z: 0 }],
  [{ x: 0, z: 0 }, { x: 1, z: 1 }],
];
const renderer = {
  id: "fixture",
  create2DOverlay: (_, notice) => ({ pin: () => ({ x: 1, z: 1,
    trails: notice.id === "segments" ? segments : undefined, trail: segments[0] }) }),
  create3DOverlay: () => ({ object: new THREE.Group(), bounds: () => ({ minX: 1, minZ: 1, maxX: 1, maxZ: 1 }) }),
};
function render(compositionId, elements, notificationCameraSources?, location = "segments") {
  root.render(<div style={{ position: "relative", width: "min(800px, 100%)", height: "min(600px, 95vh)" }}>
    <style>{".viewportRoot { width: 100%; height: 100% }"}</style>
    <View {...options} compositionId={compositionId} elements={elements} notificationCameraSources={notificationCameraSources}
      activeNotification={notificationCameraSources && { id: location }}
      activeNotificationRenderer={location === "missing" ? undefined : renderer}
      onClearNotification={() => render(compositionId, elements)} />
  </div>);
}
const focusElements = [
  { ...camera, props: { camera_id: "cam", calibrated_views: [b, a] } },
  { ...camera, id: "floor", props: { camera_id: "other",
    panorama_mapping: { status: "ready", source_id: "b", job_id: "saved", revision: 1 } } },
];
window.showNotification = (origins, location) => render("initial", focusElements,
  origins && new Map(origins.map(([id, sources]) => [id, new Set(sources)])), location);
window.show = (compositionId, valid = true) => {
  const calibrated_views = valid ? [b, a] : [calibration("elsewhere", "sub", 0, 0)];
  const element = { ...camera, props: { camera_id: "cam", calibrated_views } };
  render(compositionId, [element]);
};
window.show("initial");

// Two named controls occupy one physical position. The host records the chosen
// intent instead of issuing any commands.
window.activations = [];
window.showControls = (compositionId = "initial", overlap = true) => {
  const devices = ["Yard", "Washer"].map((name, index) => ({
    ...camera, id: name, type: "device", name, props: {}, position: { x: overlap ? 0 : index * 10, y: 0, z: 0 },
  }));
  const device = {
    primaryAction: () => true,
    renderActionModal: () => null,
    getMain2DMarker: ({ element }) => ({ title: element.name, x: element.position.x, z: element.position.z }),
    create3D: () => ({ object: new THREE.Mesh(new THREE.BoxGeometry(0.5, 0.5, 0.5)) }),
  };
  root.render(<div style={{ position: "relative", width: "min(800px, 100%)", height: "min(600px, 95vh)" }}>
    <style>{`
      .viewportRoot { width: 100%; height: 100% }
      .main2dMarkerButton { position: absolute; width: 44px; height: 44px; transform: translate(-50%,-50%) }
      .modalBackdrop { position: fixed; inset: 0; z-index: 10; background: white }
      .main2dClusterPrimary { min-height: 52px; min-width: 180px }
      .spatialProjectionNotice { pointer-events: none }
    `}</style>
    <View {...options} compositionId={compositionId} elements={devices} elementTypesById={{ device }}
      onElementActivated={(id, intent) => window.activations.push({ id, intent })} />
  </div>);
};
