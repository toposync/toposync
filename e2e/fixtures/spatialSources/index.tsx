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
const i18n = { t: key => spatialVideoTranslations.en[key] || key, useI18n: () => i18n };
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
const options = { i18n, compositionName: "Test", elementTypesById: {}, viewSettings: { wallHeight: 3, wallHeightPreset: "high" } };
const root = createRoot(document.getElementById("root")!);
const View = localStorage.getItem("dimension") === "3" ? SpatialVideo3DView : SpatialVideoView;
window.show = (compositionId, valid = true) => {
  const calibrated_views = valid ? [b, a] : [calibration("elsewhere", "sub", 0, 0)];
  const element = { ...camera, props: { camera_id: "cam", calibrated_views } };
  root.render(<div style={{ position: "relative", width: 800, height: 600 }}>
    <View {...options} compositionId={compositionId} elements={[element]} />
  </div>);
};
window.show("initial");
