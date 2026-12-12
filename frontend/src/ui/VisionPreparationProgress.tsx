import React, { useEffect, useState } from "react";
import { i18n } from "../util/i18n";

export type PreparationProgress = {
  progressMode?: string;
  startedAt?: number;
  finishedAt?: number;
  lastActivityAt?: number;
  bytesCompleted?: number;
  bytesTotal?: number;
};

export function parsePreparationProgress(raw: Record<string, unknown>): PreparationProgress {
  return {
    progressMode: String(raw.progress_mode || "indeterminate"),
    startedAt: Number(raw.started_at || 0),
    finishedAt: Number(raw.finished_at || 0),
    lastActivityAt: Number(raw.last_activity_at || 0),
    bytesCompleted: Number(raw.bytes_completed || 0),
    bytesTotal: Number(raw.bytes_total || 0),
  };
}

export function VisionPreparationProgress({ job }: {
  job: PreparationProgress & { status: string; phase: string; progressPct: number };
}): React.ReactElement {
  const { t } = i18n.useI18n();
  const [now, setNow] = useState(() => Date.now() / 1000);
  const active = ["queued", "installing", "downloading", "verifying", "canceling"].includes(job.status);
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(timer);
  }, [active]);
  const elapsed = job.startedAt ? Math.max(0, Math.floor((job.finishedAt || now) - job.startedAt)) : 0;
  const phase = t(`core.ui.pipelines.panels.yolo.install_phase.${job.phase || "queued"}`, {}, job.phase);
  const progress = Math.max(0, Math.min(100, Math.round(job.progressPct || 0)));
  const determined = job.progressMode === "determinate";
  return <div className="pipelinesStepHint" role="status" aria-live="polite">
    <div>{phase}{active && determined ? ` (${progress}%)` : ""}</div>
    {active ? <progress aria-label={phase} max={100} value={determined ? progress : undefined} /> : null}
    <div>{t("core.ui.vision.preparation.elapsed", { seconds: elapsed })}</div>
    {active ? <div>{job.lastActivityAt
      ? t("core.ui.vision.preparation.activity", { seconds: Math.max(0, Math.floor(now - job.lastActivityAt)) })
      : t("core.ui.vision.preparation.silent")}</div> : null}
    {active && Number(job.bytesTotal) > 0 ? <div>{job.bytesCompleted} / {job.bytesTotal} bytes</div> : null}
    {job.status === "completed" ? <div>{t("core.ui.vision.preparation.next")}</div> : null}
  </div>;
}
