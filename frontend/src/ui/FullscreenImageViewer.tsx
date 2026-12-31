import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { i18n } from "../util/i18n";
import { Icon } from "./Icon";
import { StoredImageEvidence } from "./StoredImageEvidence";
import { activateModalFocus, isActiveModalFocus } from "./modalFocus";

export type FullscreenImageViewerItem = {
  id: string;
  url: string;
  label?: string;
  meta?: string;
};

type Props = {
  open: boolean;
  items: FullscreenImageViewerItem[];
  index: number;
  onIndexChange: (index: number) => void;
  onClose: () => void;
  onImageError?: (url: string) => void;
  swipe?: boolean;
  pagination?: { total: number; loading: boolean; retry?: () => void };
};

function getFullscreenElement(): Element | null {
  if (typeof document === "undefined") return null;
  const anyDoc = document as any;
  return anyDoc.fullscreenElement || anyDoc.webkitFullscreenElement || anyDoc.mozFullScreenElement || anyDoc.msFullscreenElement || null;
}

function exitFullscreenIfActive(): void {
  if (typeof document === "undefined" || !getFullscreenElement()) return;
  const anyDoc = document as any;
  const exit =
    typeof document.exitFullscreen === "function"
      ? document.exitFullscreen.bind(document)
      : typeof anyDoc.webkitExitFullscreen === "function"
        ? anyDoc.webkitExitFullscreen.bind(document)
        : typeof anyDoc.mozCancelFullScreen === "function"
          ? anyDoc.mozCancelFullScreen.bind(document)
          : typeof anyDoc.msExitFullscreen === "function"
            ? anyDoc.msExitFullscreen.bind(document)
            : null;
  try {
    const result = exit?.();
    if (result && typeof result.catch === "function") result.catch(() => undefined);
  } catch {
    // Fullscreen exit is best-effort.
  }
}

export function requestFullscreenImageViewer(target?: Element | null): void {
  if (typeof document === "undefined") return;
  const root = target ?? document.documentElement;
  const anyRoot = root as any;
  const request =
    typeof anyRoot.requestFullscreen === "function"
      ? anyRoot.requestFullscreen.bind(root)
      : typeof anyRoot.webkitRequestFullscreen === "function"
        ? anyRoot.webkitRequestFullscreen.bind(root)
        : typeof anyRoot.mozRequestFullScreen === "function"
          ? anyRoot.mozRequestFullScreen.bind(root)
          : typeof anyRoot.msRequestFullscreen === "function"
            ? anyRoot.msRequestFullscreen.bind(root)
            : null;
  if (!request) return;
  try {
    const result = request();
    if (result && typeof result.catch === "function") result.catch(() => undefined);
  } catch {
    // Opening the viewer still works when the browser denies fullscreen.
  }
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!target || !(target instanceof Element)) return false;
  const tag = target.tagName.toLowerCase();
  return tag === "input" || tag === "textarea" || tag === "select" || Boolean((target as HTMLElement).isContentEditable);
}

export function FullscreenImageViewer({ open, items, index, onIndexChange, onClose, onImageError, swipe = false, pagination }: Props): React.ReactElement | null {
  const { t } = i18n.useI18n();
  const loaded = items.length;
  const total = pagination?.total ?? loaded;
  const currentIndex = Math.max(0, Math.min(index, loaded - 1));
  const activeItem = items[currentIndex] ?? null;
  // The last loaded image is not necessarily the last image in the gallery.
  const canGoBack = pagination ? currentIndex > 0 : loaded > 1;
  const canGoForward = pagination ? currentIndex + 1 < loaded : loaded > 1;
  const touchStart = useRef<React.Touch>();
  const [unavailable, setUnavailable] = useState<string>();
  const panelRef = useRef<HTMLDivElement>(null);
  const visible = open && activeItem !== null;

  const showPrev = useCallback(() => {
    if (canGoBack) onIndexChange((currentIndex - 1 + loaded) % loaded);
  }, [canGoBack, currentIndex, onIndexChange, loaded]);

  const showNext = useCallback(() => {
    if (canGoForward) onIndexChange((currentIndex + 1) % loaded);
  }, [canGoForward, currentIndex, onIndexChange, loaded]);

  const close = useCallback(() => {
    onClose();
    exitFullscreenIfActive();
  }, [onClose]);
  const closeRef = useRef(close);
  useLayoutEffect(() => { closeRef.current = close; });
  useLayoutEffect(() => {
    if (!visible || !panelRef.current) return;
    return activateModalFocus(panelRef.current, () => closeRef.current());
  }, [visible]);

  useEffect(() => {
    if (!open || loaded > 0) return;
    close();
  }, [close, open, loaded]);

  useEffect(() => {
    if (!open || index === currentIndex) return;
    onIndexChange(currentIndex);
  }, [currentIndex, index, onIndexChange, open]);

  useEffect(() => {
    if (!open) return;

    function onKeyDown(event: KeyboardEvent): void {
      if (!isActiveModalFocus(panelRef.current) || event.defaultPrevented || isEditableTarget(event.target)) return;
      if (event.key === "ArrowLeft") {
        event.preventDefault();
        event.stopPropagation();
        showPrev();
      } else if (event.key === "ArrowRight") {
        event.preventDefault();
        event.stopPropagation();
        showNext();
      }
    }

    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [close, open, showNext, showPrev]);

  useEffect(() => {
    if (!open) return;

    function onFullscreenChange(): void {
      if (!getFullscreenElement()) onClose();
    }

    document.addEventListener("fullscreenchange", onFullscreenChange);
    document.addEventListener("webkitfullscreenchange", onFullscreenChange as EventListener);
    return () => {
      document.removeEventListener("fullscreenchange", onFullscreenChange);
      document.removeEventListener("webkitfullscreenchange", onFullscreenChange as EventListener);
    };
  }, [onClose, open]);

  if (!open || !activeItem || typeof document === "undefined") return null;

  return createPortal(
    <div ref={panelRef} tabIndex={-1} className={pagination ? "fullscreenImageViewerBackdrop isCaptureViewer" : "fullscreenImageViewerBackdrop"}
      role="dialog" aria-modal="true" aria-label={t("core.ui.image_viewer.title", {}, "Image viewer")}>
      <div className="fullscreenImageViewerHeader">
        <div className="fullscreenImageViewerTitle">{activeItem.label || t("core.ui.image_viewer.title", {}, "Image viewer")}</div>
        <button
          className="iconButton fullscreenImageViewerButton"
          type="button"
          onClick={close}
          aria-label={t("core.ui.image_viewer.close", {}, "Close image viewer")}
          title={t("core.ui.image_viewer.close", {}, "Close image viewer")}
        >
          <Icon name="xmark" />
        </button>
      </div>

      <div className="fullscreenImageViewerStage">
        <button
          className="iconButton fullscreenImageViewerButton fullscreenImageViewerNav isPrev"
          type="button"
          onClick={showPrev}
          disabled={!canGoBack}
          aria-label={t("core.ui.image_viewer.previous", {}, "Previous image")}
          title={t("core.ui.image_viewer.previous", {}, "Previous image")}
        >
          <Icon name="chevron-left" />
        </button>

        <div className="fullscreenImageViewerImageBox"
          onTouchStart={swipe ? event => {
            touchStart.current = event.touches.length === 1 && (window.visualViewport?.scale ?? 1) === 1
              ? event.touches[0] : undefined;
          } : undefined}
          onTouchCancel={swipe ? () => { touchStart.current = undefined; } : undefined}
          onTouchEnd={swipe ? event => {
            const start = touchStart.current;
            touchStart.current = undefined;
            const end = event.changedTouches[0];
            if (!start || !end || end.identifier !== start.identifier || event.touches.length) return;
            const distance = end.clientX - start.clientX;
            if (Math.abs(distance) < 48 || Math.abs(distance) < 2 * Math.abs(end.clientY - start.clientY)) return;
            if (distance < 0) showNext();
            else showPrev();
          } : undefined}
        >
          {pagination && unavailable === activeItem.url ? <div className="captureMissing" role="status">
            <Icon name="image" />{t("core.ui.captures.expired")}
          </div> : <StoredImageEvidence
            url={activeItem.url}
            label={activeItem.label || ""}
            hideEmptyMessage={Boolean(pagination)}
            onError={() => {
              if (pagination) setUnavailable(activeItem.url);
              onImageError?.(activeItem.url);
            }}
          />}
        </div>

        <button
          className="iconButton fullscreenImageViewerButton fullscreenImageViewerNav isNext"
          type="button"
          onClick={showNext}
          disabled={!canGoForward}
          aria-label={t("core.ui.image_viewer.next", {}, "Next image")}
          title={t("core.ui.image_viewer.next", {}, "Next image")}
        >
          <Icon name="chevron-right" />
        </button>
      </div>

      <div className="fullscreenImageViewerFooter">
        <div className="fullscreenImageViewerCaption">
          {activeItem.meta ? <span>{activeItem.meta}</span> : null}
          <span className="fullscreenImageViewerCounter" aria-live="polite">
            {t("core.ui.image_viewer.counter", { current: currentIndex + 1, total }, `${currentIndex + 1} / ${total}`)}
          </span>
          {!canGoForward && pagination?.loading && <span role="status">{t("core.ui.captures.loading")}</span>}
          {!canGoForward && pagination?.retry && <button type="button" className="pillButton" onClick={pagination.retry}>
            {t("core.actions.retry")}
          </button>}
        </div>
      </div>
    </div>,
    document.body,
  );
}
