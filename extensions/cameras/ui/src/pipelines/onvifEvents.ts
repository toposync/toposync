import { requestJson } from "@toposync/plugin-api";

export type CameraOnvifEventItem = {
  name: string;
  type?: string;
};

export type CameraOnvifEventDescriptor = {
  topic: string;
  qualified_topic?: string;
  source?: Record<string, string>;
  key?: Record<string, string>;
  known?: boolean;
  available?: boolean;
  item_name?: string;
  item_type?: string;
  is_property?: boolean;
  is_boolean?: boolean;
  label?: string;
  source_items?: CameraOnvifEventItem[];
  key_items?: CameraOnvifEventItem[];
  data_items?: CameraOnvifEventItem[];
};

export type CameraOnvifEventsResponse = {
  camera_id: string;
  camera_name?: string;
  available?: boolean;
  error?: string;
  event_xaddr?: string;
  observed_states?: CameraOnvifEventDescriptor[];
  boolean_states: CameraOnvifEventDescriptor[];
  events: CameraOnvifEventDescriptor[];
};

export async function getCameraOnvifEvents(
  cameraId: string,
  signal?: AbortSignal,
): Promise<CameraOnvifEventsResponse> {
  const body = await requestJson<Partial<CameraOnvifEventsResponse>>(
    `/api/cameras/cameras/${encodeURIComponent(cameraId)}/onvif/events`, { signal },
  );
  return {
    camera_id: String(body.camera_id || cameraId),
    camera_name: String(body.camera_name || ""),
    available: Boolean(body.available),
    error: String(body.error || ""),
    event_xaddr: String(body.event_xaddr || ""),
    boolean_states: Array.isArray(body.boolean_states) ? body.boolean_states : [],
    events: Array.isArray(body.events) ? body.events : [],
  };
}
