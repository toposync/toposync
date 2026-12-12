import React, { useEffect, useRef, useState } from "react";
import { resolveToposyncUrl, type InspectionNode } from "@toposync/plugin-api";
import { i18n } from "../../util/i18n";
import { inspectionRead } from "./inspectionRead";
import { readInspectionResponse } from "./pairedInspection";

type Sample = { node: InspectionNode; revision: string };
type DecodedFrame = Sample & { url: string; width: number; height: number };
type ImageState = "waiting_image" | "frame_expired" | "image_failed";

export function InspectionStageImage({ session, node, revision, now, boxes, onAccessLost }: {
  session: string; node?: InspectionNode; revision: string; now: number; boxes: boolean; onAccessLost: () => void;
}) {
  const { t } = i18n.useI18n();
  const [pending, setPending] = useState<Sample | null>(null);
  const [decoded, setDecoded] = useState<DecodedFrame | null>(null);
  const [status, setStatus] = useState<ImageState>("waiting_image");
  const attempted = useRef<number | null>(null);
  const owned = useRef("");
  useEffect(() => () => { if (owned.current) URL.revokeObjectURL(owned.current); }, []);

  useEffect(() => {
    if (pending || !node?.image_available || node.image_sequence == null ||
        !node.expires_at || node.expires_at * 1000 <= Date.now() || attempted.current === node.image_sequence) return;
    attempted.current = node.image_sequence;
    setPending({ node, revision });
  }, [node, pending, revision]);

  useEffect(() => {
    if (!pending) return;
    const sample = pending;
    const controller = new AbortController();
    const expires = Number(sample.node.expires_at) * 1000;
    const path = "/api/pipeline-inspection/" + encodeURIComponent(session) + "/images/" +
      encodeURIComponent(sample.node.node_id) + "/" + sample.node.image_sequence;
    let retry = 0;
    setStatus("waiting_image");
    async function load(secondAttempt: boolean) {
      let url = "";
      let httpStatus = 0;
      try {
        const bytes = await inspectionRead(async signal => {
          const response = await fetch(resolveToposyncUrl(path), { signal, credentials: "same-origin", cache: "no-store" });
          httpStatus = response.status;
          if (!response.ok) throw new Error("inspection_image_unavailable");
          return readInspectionResponse(response);
        }, controller.signal);
        if (controller.signal.aborted) return;
        url = URL.createObjectURL(new Blob([new Uint8Array(bytes).buffer], { type: "image/jpeg" }));
        const image = new Image();
        image.src = url;
        await image.decode();
        if (controller.signal.aborted) return;
        if (Date.now() >= expires) {
          setStatus("frame_expired");
        } else {
          if (owned.current) URL.revokeObjectURL(owned.current);
          owned.current = url;
          setDecoded({ ...sample, url, width: image.naturalWidth, height: image.naturalHeight });
          url = "";
        }
      } catch {
        if (controller.signal.aborted) return;
        if ([401, 403, 404, 409].includes(httpStatus)) {
          onAccessLost();
          return;
        }
        if (httpStatus === 410 || Date.now() >= expires) {
          setStatus("frame_expired");
        } else {
          setStatus(httpStatus === 429 ? "waiting_image" : "image_failed");
          if (!secondAttempt && Date.now() + 200 < expires) {
            retry = window.setTimeout(() => void load(true), 200);
            return;
          }
        }
      } finally {
        if (url) URL.revokeObjectURL(url);
      }
      if (!controller.signal.aborted) setPending(null);
    }
    void load(false);
    return () => { controller.abort(); window.clearTimeout(retry); };
  }, [session, pending, onAccessLost]);

  useEffect(() => {
    if (!decoded) return;
    const timer = window.setTimeout(() => {
      if (owned.current === decoded.url) {
        URL.revokeObjectURL(decoded.url);
        owned.current = "";
      }
      setDecoded(null);
      setStatus(previous => previous === "waiting_image" ? "frame_expired" : previous);
    }, Math.max(0, Number(decoded.node.expires_at) * 1000 - Date.now()));
    return () => window.clearTimeout(timer);
  }, [decoded]);

  const frame = decoded && Number(decoded.node.expires_at) * 1000 > now ? decoded : null;
  const expired = node?.state === "expired" || (node?.expires_at != null && node.expires_at * 1000 <= now);
  return <>
    <div className="pipelineInspectionStage">
      {frame ? <div className="pipelineInspectionImage" style={{ aspectRatio: frame.width + " / " + frame.height,
        width: "min(100%, " + (frame.width / frame.height * 100) + "cqh)" }}>
        <img src={frame.url} alt={t("inspection.frame")} />
        <svg viewBox="0 0 1 1" preserveAspectRatio="none" aria-hidden="true">
          {boxes && frame.node.detections.map((detection, index) => <rect key={index}
            x={detection.box[0]} y={detection.box[1]} width={detection.box[2] - detection.box[0]} height={detection.box[3] - detection.box[1]} />)}
        </svg>
      </div> : <p>{t("inspection." + (expired && status === "waiting_image" ? "frame_expired" : status))}</p>}
    </div>
    {frame && boxes && <ul>{frame.node.detections.map((detection, index) => <li key={index}>
      {detection.label} · {t("inspection.score")}: {detection.score.toFixed(3)}
    </li>)}</ul>}
    {frame && <details><summary>{frame.node.node_id}</summary><pre>{JSON.stringify({
      frame: frame.node.frame, geometry: frame.node.geometry, model: frame.node.model_id, revision: frame.revision,
    }, null, 2)}</pre></details>}
  </>;
}
