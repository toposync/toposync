import type { Main2DMarker } from "@toposync/plugin-api";

export type ViewTransform = { scale: number; x: number; y: number };

export type Main2DMarkerStage = Main2DMarker & {
  id: string;
  elementId: string;
  stageX: number;
  stageY: number;
};

export type Main2DMarkerEntry =
  | (Main2DMarkerStage & {
      kind: "single";
      screenX: number;
      screenY: number;
    })
  | {
      kind: "cluster";
      id: string;
      markers: Array<Main2DMarkerStage & { screenX: number; screenY: number }>;
      screenX: number;
      screenY: number;
      title: string;
    };

export function clusterMain2DMarkers(args: {
  markers: Main2DMarkerStage[];
  transform: ViewTransform;
  thresholdPx: number;
  clusterTitle: (count: number) => string;
}): Main2DMarkerEntry[] {
  const markersWithScreen = args.markers.map((marker) => ({
    ...marker,
    screenX: args.transform.x + marker.stageX * args.transform.scale,
    screenY: args.transform.y + marker.stageY * args.transform.scale,
  }));

  if (markersWithScreen.length === 0) return [];

  const parent = Array.from({ length: markersWithScreen.length }, (_, i) => i);
  const find = (x: number): number => {
    let cur = x;
    while (parent[cur] !== cur) {
      parent[cur] = parent[parent[cur]];
      cur = parent[cur];
    }
    return cur;
  };
  const union = (a: number, b: number): void => {
    const ra = find(a);
    const rb = find(b);
    if (ra !== rb) parent[rb] = ra;
  };

  const cellSize = Math.max(1, args.thresholdPx);
  const cells = new Map<string, number[]>();
  const cellKey = (x: number, y: number) => `${x}:${y}`;
  for (let i = 0; i < markersWithScreen.length; i += 1) {
    const marker = markersWithScreen[i];
    const cx = Math.floor(marker.screenX / cellSize);
    const cy = Math.floor(marker.screenY / cellSize);
    for (let oy = -1; oy <= 1; oy += 1) {
      for (let ox = -1; ox <= 1; ox += 1) {
        const indices = cells.get(cellKey(cx + ox, cy + oy));
        if (!indices) continue;
        for (const j of indices) {
          const other = markersWithScreen[j];
          const dx = Math.abs(marker.screenX - other.screenX);
          const dy = Math.abs(marker.screenY - other.screenY);
          if (dx < args.thresholdPx && dy < args.thresholdPx) union(i, j);
        }
      }
    }
    const key = cellKey(cx, cy);
    const bucket = cells.get(key) ?? [];
    bucket.push(i);
    cells.set(key, bucket);
  }

  const groups = new Map<number, number[]>();
  for (let i = 0; i < markersWithScreen.length; i += 1) {
    const root = find(i);
    const list = groups.get(root) ?? [];
    list.push(i);
    groups.set(root, list);
  }

  const out: Main2DMarkerEntry[] = [];
  for (const indices of groups.values()) {
    if (indices.length === 1) {
      out.push({ kind: "single", ...markersWithScreen[indices[0]] });
      continue;
    }

    const markers = indices.map((idx) => markersWithScreen[idx]);
    markers.sort((a, b) => a.title.localeCompare(b.title) || a.id.localeCompare(b.id));
    out.push({
      kind: "cluster",
      id: markers.map((marker) => marker.id).join("|"),
      markers,
      screenX: markers.reduce((sum, marker) => sum + marker.screenX, 0) / markers.length,
      screenY: markers.reduce((sum, marker) => sum + marker.screenY, 0) / markers.length,
      title: args.clusterTitle(markers.length),
    });
  }

  out.sort((a, b) => {
    const dy = a.screenY - b.screenY;
    if (Math.abs(dy) > 0.1) return dy;
    return a.screenX - b.screenX;
  });
  return out;
}
