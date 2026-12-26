import React, { useEffect, useRef, useState } from "react";
import type { HostI18n } from "@toposync/plugin-api";
import { CameraPanoramaRequestError, fetchCameraPanoramaJob, updateCameraPanorama } from "../api/camerasApi";
import type { CameraPanoramaJob } from "../types";

export type MappingRecoveryTarget = { jobId: string; compositionId: string; elementId: string };
type RecoveryAction = "return-framing" | "verify-return" | "cancel";

// A saved mapping owns its own return reference, separate from the source capture.
export function MappingRecovery({ cameraId, sourceId, target, i18n, disabled, onBusy }: {
  cameraId: string; sourceId: string; target: MappingRecoveryTarget; i18n: HostI18n;
  disabled: boolean; onBusy: (busy: boolean) => void;
}): React.ReactElement {
  const { t } = i18n.useI18n();
  const text = (key: string) => t(`ext.cameras.panorama.${key}`, {}, t("ext.cameras.panorama.request_failed"));
  const { jobId, compositionId, elementId } = target;
  const [job, setJob] = useState<CameraPanoramaJob | null>(null);
  const [error, setError] = useState("");
  const [action, setAction] = useState<RecoveryAction | null>(null);
  const [refresh, setRefresh] = useState(0);
  const sequence = useRef(0);
  const stopButton = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    const button = stopButton.current;
    if (!button || action === "cancel") return;
    // A sticky settings header can cover the button on a narrow screen.
    const { left, top, width, bottom } = button.getBoundingClientRect();
    if ([top + 4, bottom - 4].some(y => !button.contains(document.elementFromPoint(left + width / 2, y)))) {
      button.scrollIntoView({ block: "center", behavior: "instant" });
    }
  }, [action]);

  useEffect(() => {
    const controller = new AbortController();
    setJob(null);
    setError("");
    void fetchCameraPanoramaJob(cameraId, jobId, controller.signal).then(result => {
      if (!controller.signal.aborted) setJob(result);
    }).catch(() => {
      if (!controller.signal.aborted) setError("request_failed");
    });
    return () => { controller.abort(); sequence.current++; onBusy(false); };
  }, [cameraId, jobId, compositionId, elementId, refresh, onBusy]);

  const matches = job && job.camera_id === cameraId && job.source_id === sourceId && job.id === jobId
    && job.composition_id === compositionId && job.element_id === elementId;
  const navigation = matches ? job.navigation : null;
  const stopped = job?.stop_confirmed === true;
  const restored = stopped && navigation?.phase === "complete" && navigation.physical_state === "restored" && !navigation.can_return;
  const canReturn = stopped && navigation?.physical_state === "stopped" && navigation.can_return === true && !navigation.verify_only;
  const canVerify = navigation?.can_return === true && ["failed", "interrupted", "complete"].includes(navigation.phase);

  async function operate(next: RecoveryAction) {
    if (!job || !matches) return;
    if (next !== "cancel") {
      if (action || disabled || (next === "verify-return" ? !canVerify : !canReturn)) return;
      if (!window.confirm(text(next === "verify-return" ? "confirm_verify_return" : "confirm_recovery"))) return;
    }
    // Stop can finish before the outstanding return request. Only the latest response owns the UI.
    const request = ++sequence.current;
    setError("");
    setAction(next);
    onBusy(true);
    try {
      const result = await updateCameraPanorama(cameraId, job.id, next, { revision: job.revision });
      if (request === sequence.current) setJob(result);
    } catch (failure) {
      if (request !== sequence.current) return;
      setError(failure instanceof CameraPanoramaRequestError
        ? failure.status === 403 ? "recovery_denied" : `error_${failure.code}` : "request_failed");
    } finally {
      if (request === sequence.current) { setAction(null); onBusy(false); }
    }
  }

  function status(): string {
    if (action === "verify-return") return "verifying_return";
    if (action) return action === "cancel" ? "cancelling" : "returning_camera";
    if (error) return error;
    if (!job) return "loading";
    if (!matches) return "error_camera_configuration_changed";
    if (restored) return "camera_framing_restored";
    if (!stopped) return "stop_unconfirmed";
    if (canVerify && !canReturn) return "verify_return_help";
    return canReturn ? "recovery_help" : "error_return_reference_unavailable";
  }

  return <div className={restored ? "sourcePanoramaSuccess" : "sourcePanoramaNotice"} data-testid="mapping-recovery">
    <p role="status">{text(status())}</p>
    {canVerify && !action && !error ? <button type="button" className="chipButton" disabled={disabled}
      onClick={() => void operate("verify-return")}>{text("verify_return")}</button> : null}
    {action ? <button ref={stopButton} className="dangerButton" type="button" style={{ transition: "none" }} disabled={action === "cancel"}
      onClick={() => void operate("cancel")}>{text("stop_camera")}</button>
      : error || (matches && !stopped) ? <button type="button" className="chipButton"
        onClick={() => setRefresh(value => value + 1)}>{t("ext.cameras.source_panorama.check_again")}</button>
      : canReturn ? <button type="button" className="chipButton" disabled={disabled}
        onClick={() => void operate("return-framing")}>{text("return_camera_framing")}</button> : null}
  </div>;
}
