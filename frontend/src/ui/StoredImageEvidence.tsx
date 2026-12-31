import React, { useEffect, useState } from "react";
import { fetchToposync } from "@toposync/plugin-api";
import { i18n } from "../util/i18n";

type Annotation = { id: string; label: string; confidence?: number; overlay_status?: string; polygon?: number[][] };
export type ImageEvidence = {
  image_size?: number[];
  annotations: Annotation[];
  distance?: number;
  coordinate_space?: string;
  distance_quality?: string;
};

export function EvidenceOverlay({ evidence, url, label, shown }: {
  evidence: ImageEvidence; url: string; label: string; shown: boolean;
}) {
  const [width, height] = evidence.image_size ?? [];
  if (!(width > 0 && height > 0)) return <img className="fullscreenImageViewerImage" src={url} alt={label} />;
  return <svg width="100%" height="100%" viewBox={`0 0 ${width} ${height}`} role="img" aria-label={label}>
    <image href={url} width={width} height={height} />
    {shown && evidence.annotations.map((item, index) => item.overlay_status === "matched" &&
      item.polygon?.length === 4 && item.polygon.every(p => p.length === 2 && p.every(Number.isFinite)) ?
      <g key={item.id}>
        <polygon points={item.polygon.map(p => p.join(",")).join(" ")} fill="none"
          stroke={index === 0 ? "#00ffff" : "#ffff00"} strokeWidth={3} vectorEffect="non-scaling-stroke" />
        <text x={item.polygon[0][0]} y={Math.max(height * .025, item.polygon[0][1] - 5)}
          fontSize={height * .025} fill="white" stroke="black" strokeWidth={height * .003} paintOrder="stroke">
          {`${index + 1}: ${item.label}`}
        </text>
      </g> : null)}
  </svg>;
}

export function StoredImageEvidence({ url, label, onError, hideEmptyMessage }: {
  url: string; label: string; onError?: () => void; hideEmptyMessage?: boolean;
}) {
  const [loaded, setLoaded] = useState<{ url: string; evidence: ImageEvidence | null; failed?: boolean } | null>(null);
  const [shown, setShown] = useState(true);
  const evidence = loaded?.url === url ? loaded.evidence : null;
  const t = i18n.t.bind(i18n);
  useEffect(() => {
    const parsed = new URL(url, window.location.href);
    const files = parsed.pathname.indexOf("/files/");
    if (parsed.origin !== window.location.origin || files < 0) return;
    const controller = new AbortController();
    const rel = decodeURIComponent(parsed.pathname.slice(files + 7));
    fetchToposync(`/api/pipeline-image-evidence?rel_path=${encodeURIComponent(rel)}`, {
      credentials: "same-origin", signal: controller.signal,
    }).then(async response => {
      if (!response.ok) throw new Error("Evidence unavailable");
      const body = await response.json();
      if (!controller.signal.aborted) setLoaded({ url, evidence:
        body.evidence && Array.isArray(body.evidence.annotations) ? body.evidence : null });
    }).catch(() => { if (!controller.signal.aborted) setLoaded({ url, evidence: null, failed: true }); });
    return () => controller.abort();
  }, [url]);
  const quality = evidence?.distance_quality;
  const description = quality === "extrapolated"
    ? t("core.ui.image_evidence.extrapolated", {}, "Estimativa extrapolada")
    : quality === "within_support" ? t("core.ui.image_evidence.supported", {}, "Estimativa na área calibrada")
    : quality === "image" ? t("core.ui.image_evidence.image", {}, "Distância na imagem")
    : t("core.ui.image_evidence.unknown", {}, "Qualidade métrica não registrada");
  return <>
    {evidence ? <EvidenceOverlay evidence={evidence} url={url} label={label} shown={shown} />
      : <img className="fullscreenImageViewerImage" src={url} alt={label} onError={onError} />}
    {loaded?.url === url && (evidence || loaded.failed || !hideEmptyMessage) && <div style={{ position: "absolute", bottom: 0, left: 0, right: 0,
      background: "rgba(0,0,0,.85)", color: "white", padding: 8, maxHeight: "30%", overflow: "auto" }}>
      {evidence ? <>
        <label><input type="checkbox" checked={shown} onChange={event => setShown(event.target.checked)} />
          {t("core.ui.image_evidence.show", {}, "Mostrar par selecionado")}</label>
        <div>{description}{Number.isFinite(evidence.distance) ? `: ${evidence.distance!.toFixed(2)}${evidence.coordinate_space === "world" ? " m" : ""}` : ""}</div>
        {evidence.annotations.map((item, index) => <div key={item.id}>
          {index + 1}. {item.label} — {item.id}
          {Number.isFinite(item.confidence) ? ` (${Math.round(item.confidence! * 100)}%)` : ""}
          {item.overlay_status === "different_capture" ? ` — ${t("core.ui.image_evidence.historical", {}, "outra captura; sem caixa neste quadro")}`
            : item.overlay_status !== "matched" ? ` — ${t("core.ui.image_evidence.no_box", {}, "sem geometria compatível para desenhar caixa")}` : ""}
        </div>)}
      </> : loaded.failed ? t("core.ui.image_evidence.failed", {}, "Não foi possível consultar a evidência")
        : t("core.ui.image_evidence.legacy", {}, "Membros selecionados não registrados nesta imagem")}
    </div>}
  </>;
}
