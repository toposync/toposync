import React, { useEffect, useMemo, useState } from "react";

type Point = { x: number; z: number };
type Layer = "structural" | "models" | "images";
type Shape =
  | { layer: "structural"; points: Point[]; opacity: number }
  | { layer: "models" | "images"; width: number; height: number; source: SVGImageElement };

// The extensions are bundled separately. Bound decoded shadow pixels even
// when a composition contains very large areas or hundreds of models.
const available: Record<Layer, number> = { structural: 5_000_000, models: 2_000_000, images: 1_000_000 };
const margin = 0.18;
const pending = new Set<() => void>();
let frame: number | null = null;

function processShadows() {
  const start = performance.now();
  for (const draw of pending) {
    pending.delete(draw);
    draw();
    if (performance.now() - start >= 4) break;
  }
  frame = pending.size ? requestAnimationFrame(processShadows) : null;
}

function bounds(shape: Shape) {
  if (shape.layer !== "structural") {
    return { x: -shape.width / 2, y: -shape.height / 2, width: shape.width, height: shape.height };
  }
  let x = Infinity, y = Infinity, right = -Infinity, bottom = -Infinity;
  for (const point of shape.points) {
    x = Math.min(x, point.x);
    y = Math.min(y, point.z);
    right = Math.max(right, point.x);
    bottom = Math.max(bottom, point.z);
  }
  return { x, y, width: right - x, height: bottom - y };
}

function prepare(shape: Shape) {
  const box = bounds(shape);
  const width = box.width + 2 * margin;
  const height = box.height + 2 * margin;
  const budget = Math.min(available[shape.layer], 2_000_000);
  if (!(box.width > 0 && box.height > 0) || !Number.isFinite(width + height) || budget < 64) return null;
  const scale = Math.min(48, 2048 / Math.max(width, height), Math.sqrt(budget / (width * height)) * 0.98);
  if (!(scale > 0)) return null;
  const columns = Math.min(2048, Math.ceil(width * scale));
  const rows = Math.min(2048, Math.ceil(height * scale));
  const pixels = columns * rows;
  if (pixels > budget) return null;
  const x = box.x - margin, y = box.y - margin;
  const canvas = document.createElement("canvas");
  canvas.width = columns;
  canvas.height = rows;
  const context = canvas.getContext("2d");
  if (!context) return null;

  // Place the source outside the canvas so only the blurred alpha is saved.
  // Keep the original SVG, its texture and its outline sharp at every zoom.
  const offset = columns + 10;
  context.setTransform(scale, 0, 0, scale, -x * scale - offset, -y * scale);
  context.shadowColor = "rgba(0,0,0,0.24)";
  context.shadowBlur = 0.08 * scale;
  context.shadowOffsetX = offset;
  context.shadowOffsetY = 0.035 * scale;
  if (shape.layer === "structural") {
    context.fillStyle = `rgba(0,0,0,${shape.opacity})`;
    context.beginPath();
    for (const point of shape.points) context.lineTo(point.x, point.z);
    context.closePath();
    context.fill();
  } else {
    const mask = document.createElement("canvas");
    mask.width = columns;
    mask.height = rows;
    const brush = mask.getContext("2d");
    if (!brush) return null;
    brush.setTransform(scale, 0, 0, scale, -x * scale, -y * scale);
    brush.fillStyle = shape.layer === "models" ? "rgba(0,0,0,0.12)" : "rgba(0,0,0,0.10)";
    brush.beginPath();
    brush.roundRect(box.x, box.y, box.width, box.height, shape.layer === "models" ? 0.05 : 0);
    brush.fill();
    brush.drawImage(shape.source, box.x, box.y, box.width, box.height);
    context.drawImage(mask, x, y, columns / scale, rows / scale);
  }
  return { canvas, pixels, placement: { x, y, width: columns / scale, height: rows / scale } };
}

function StaticShadow({ shape }: { shape: Shape }) {
  const [image, setImage] = useState<{
    shape: Shape;
    url: string;
    placement: ReturnType<typeof bounds>;
    release: () => void;
  } | null>(null);
  useEffect(() => {
    let disposed = false;
    let reserved = 0;
    let url: string | undefined;
    const release = () => {
      available[shape.layer] += reserved;
      reserved = 0;
      if (url) URL.revokeObjectURL(url);
      url = undefined;
    };
    const draw = () => {
      try {
        const result = prepare(shape);
        if (!result) return;
        const { canvas, placement, pixels } = result;
        reserved = pixels;
        available[shape.layer] -= pixels;
        canvas.toBlob((blob) => {
          if (disposed) return;
          if (!blob) return release();
          try {
            url = URL.createObjectURL(blob);
            setImage({ shape, url, placement, release });
          } catch {
            release();
          }
        });
      } catch {
        // A blocked or undecodable mask must never hide the original object.
        release();
      }
    };
    pending.add(draw);
    if (frame === null) frame = requestAnimationFrame(processShadows);
    return () => {
      disposed = true;
      pending.delete(draw);
      release();
    };
  }, [shape]);
  if (image?.shape !== shape) return null;
  return <image className="mainVector2dShadow" href={image.url} {...image.placement}
    preserveAspectRatio="none" pointerEvents="none" onError={() => {
      image.release();
      setImage(current => current === image ? null : current);
    }} />;
}

export function PolygonShadow({ points, opacity }: { points: Point[]; opacity: number }) {
  const origin = points[0];
  if (!origin) return null;
  const local = points.map(point => ({ x: point.x - origin.x, z: point.z - origin.z }));
  return <g transform={`translate(${origin.x} ${origin.z})`}>
    <LocalPolygonShadow points={local} opacity={opacity} />
  </g>;
}

const LocalPolygonShadow = React.memo(function LocalPolygonShadow({ points, opacity }: { points: Point[]; opacity: number }) {
  return <StaticShadow shape={{ layer: "structural", points, opacity }} />;
}, (a, b) => a.opacity === b.opacity && a.points.length === b.points.length &&
  a.points.every((point, i) => point.x === b.points[i].x && point.z === b.points[i].z));

type PreviewProps = {
  layer: "models" | "images";
  width: number;
  height: number;
  href: string;
};

export const ShadowedPreview = React.memo(function ShadowedPreview({ layer, width, height, href }: PreviewProps) {
  const [source, setSource] = useState<SVGImageElement | null>(null);
  const shape = useMemo(() => source && ({ layer, width, height, source }), [source, layer, width, height]);
  const rect = { x: -width / 2, y: -height / 2, width, height };
  return <>
    {shape && <StaticShadow shape={shape} />}
    <rect {...rect} rx={layer === "models" ? 0.05 : 0} fill={layer === "models" ? "rgba(2,6,23,0.12)" : "rgba(2,6,23,0.10)"} />
    <image href={href} {...rect} preserveAspectRatio="none"
      onLoad={event => setSource(event.currentTarget)}
      onError={() => setSource(null)} />
  </>;
});
