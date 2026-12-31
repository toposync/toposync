export const CAMERAS_EXTENSION_ID = "com.toposync.cameras";
export const CAMERA_ELEMENT_TYPE_ID = "com.toposync.cameras.camera";
export const ADD_CAMERA_TOOL_ID = "com.toposync.cameras.tool.add";

export const CAMERAS_SETTINGS_PANEL = {
  id: CAMERAS_EXTENSION_ID,
  emptyCompositionAction: "camera",
  icon: "video",
  name: { key: "ext.cameras.settings.name", fallback: "Cameras" },
  description: { key: "ext.cameras.settings.desc" },
} as const;

export const CONTROL_POINT_COLORS = [
  "#ef4444",
  "#f59e0b",
  "#22c55e",
  "#38bdf8",
  "#a855f7",
  "#f472b6",
  "#14b8a6",
  "#eab308",
];

