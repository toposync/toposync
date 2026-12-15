import type { EditorTool, HostI18n, TranslationBundle } from "@toposync/plugin-api";

import { fetchCamerasIndex } from "../api/camerasApi";
import { ADD_CAMERA_TOOL_ID, CAMERA_ELEMENT_TYPE_ID, CAMERAS_EXTENSION_ID } from "../constants";
import type { CamerasIndex } from "../types";

export const cameraPlacementTranslations: TranslationBundle = {
  "pt-BR": {
    "ext.cameras.placement.empty": "Adicione uma câmera em Configurações para posicioná-la neste espaço.",
    "ext.cameras.placement.add": "Adicionar câmera",
    "ext.cameras.placement.disabled": "Ative uma câmera e uma fonte de vídeo antes de posicioná-la neste espaço.",
    "ext.cameras.placement.configure": "Configurar câmera",
    "ext.cameras.placement.choose": "Qual câmera você quer posicionar?",
    "ext.cameras.placement.hint": "Clique na planta para posicionar {{camera}}.",
  },
  en: {
    "ext.cameras.placement.empty": "Add a camera in Settings to place it in this space.",
    "ext.cameras.placement.add": "Add camera",
    "ext.cameras.placement.disabled": "Enable a camera and a video source before placing it in this space.",
    "ext.cameras.placement.configure": "Set up camera",
    "ext.cameras.placement.choose": "Which camera would you like to place?",
    "ext.cameras.placement.hint": "Click the floor plan to place {{camera}}.",
  },
};

function availableCameras(index: CamerasIndex) {
  return index.cameras.flatMap(camera => {
    if (!camera.id || camera.enabled === false) return [];
    const videos = camera.sources?.filter(source => source.id && source.enabled && source.kind === "video") ?? [];
    const source = videos.find(item => item.is_default) ?? videos.find(item => item.role === "main") ?? videos[0];
    return source ? [{ id: camera.id, label: camera.name.trim() || camera.id, sourceId: source.id }] : [];
  });
}

export function createAddCameraTool(i18n: HostI18n): EditorTool {
  const name = { key: "ext.cameras.tool.add", fallback: "Camera" };
  return {
    id: ADD_CAMERA_TOOL_ID,
    name,
    quickAccess: name,
    description: { key: "ext.cameras.tool.add_desc" },
    icon: "video",
    group: { id: "devices", name: { key: "core.ui.tools.group.devices", fallback: "Devices" }, order: 20 },
    order: 10,
    async prepare(signal) {
      const index = await fetchCamerasIndex(signal);
      const cameras = availableCameras(index);
      const existing = index.cameras[0];
      const params: Record<string, string> = existing ? { section: "general", camera_id: existing.id } : { section: "add" };
      return {
        resources: cameras.map(({ id, label }) => ({
          id, label, hint: i18n.t("ext.cameras.placement.hint", { camera: label }),
        })),
        message: i18n.t(cameras.length ? "ext.cameras.placement.choose"
          : existing ? "ext.cameras.placement.disabled" : "ext.cameras.placement.empty"),
        settings: {
          panelId: CAMERAS_EXTENSION_ID,
          label: i18n.t(existing ? "ext.cameras.placement.configure" : "ext.cameras.placement.add"),
          params,
        },
      };
    },
    createSession({ resourceId, createElement, openEditor, onResourceUnavailable }) {
      const controller = new AbortController();
      const { signal } = controller;
      let placing = false;
      return {
        dispose: () => controller.abort(),
        getCursor: () => placing ? "wait" : "crosshair",
        onPointerEvent(event) {
          if (!resourceId || signal.aborted || placing || event.kind !== "down" || event.button !== 0) return;
          const { x, z } = event.world;
          placing = true;
          // A second tab can disable, remove or replace a source after the picker was opened.
          void fetchCamerasIndex(signal).then(index => {
            if (signal.aborted) return;
            const camera = availableCameras(index).find(item => item.id === resourceId);
            if (!camera) return onResourceUnavailable?.();
            const elementId = createElement(CAMERA_ELEMENT_TYPE_ID, {
              name: camera.label,
              position: { x, y: 0, z },
              props: { camera_id: camera.id, camera_name: camera.label, source_id: camera.sourceId, view_mode: "ceiling" },
            });
            if (elementId) openEditor(elementId);
          }, () => {
            if (!signal.aborted) onResourceUnavailable?.();
          }).finally(() => { placing = false; });
        },
      };
    },
  };
}
