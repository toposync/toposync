import React, { useState } from "react";
import { captureEventCode, captureFileUrl, type Capture } from "../../util/captures";
import { i18n } from "../../util/i18n";
import { Icon } from "../Icon";
import { PreviewImage, previewUrl } from "./PreviewImage";

export function CaptureImage({ capture, original = false }: { capture: Capture; original?: boolean }) {
  const { t } = i18n.useI18n();
  const source = captureFileUrl(capture);
  const url = original ? source : previewUrl(source);
  const [failed, setFailed] = useState("");
  if (failed === url) return <span className="captureMissing" role="img" aria-label={t("core.ui.captures.expired")}>
    <Icon name="image" /> <span>{t("core.ui.captures.expired")}</span>
  </span>;
  return <PreviewImage url={url} onFailed={setFailed} className="captureImage" />;
}

export function CaptureEventBadge({ capture }: { capture: Capture }) {
  const code = captureEventCode(capture);
  if (!code) return null;
  const identity = JSON.stringify([capture.pipeline_name, capture.event_id || code]);
  let hash = 0;
  for (const letter of identity) hash = (Math.imul(31, hash) + letter.charCodeAt(0)) >>> 0;
  return <span className="captureEventBadge" title={code} style={{ backgroundColor: `hsl(${hash % 360} 68% 78%)` }}>
    {code}
  </span>;
}
