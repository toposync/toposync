import React, { useEffect, useRef } from "react";
import { resolveToposyncUrl } from "@toposync/plugin-api";

export function previewUrl(url: string): string {
  // Preserve signed URLs and third-party sources exactly as provided.
  if (!url.startsWith(resolveToposyncUrl("/files/")) || /[?#]/.test(url) || !/\.(?:jpe?g|webp|png)$/i.test(url)) return url;
  return url + "?preview=1";
}

// Share the budget across mounted previews, including tiles inside an open sequence.
// A capture may be an original image, so avoid starting all visible downloads at once.
const queued = new Set<() => void>();
let inFlight = 0;
function drain() {
  for (const start of queued) {
    if (inFlight >= 4) break;
    queued.delete(start);
    ++inFlight;
    start();
  }
}

type Props = {
  url: string;
  className?: string;
  onFailed: (url: string) => void;
  observe?: boolean;
};

export function PreviewImage({ url, className, onFailed, observe }: Props) {
  const ref = useRef<HTMLImageElement>(null);
  useEffect(() => {
    const image = ref.current;
    if (!image || !url) return;
    let active = false;
    let disposed = false;
    const release = () => {
      if (!active) return;
      active = false;
      --inFlight;
      drain();
    };
    const start = () => {
      observer?.disconnect();
      active = true;
      image.onload = release;
      image.onerror = () => { onFailed(url); release(); };
      image.src = url;
    };
    // Skip tiles swept through during fast scrolling.
    let delay: number | undefined;
    const schedule = () => {
      window.clearTimeout(delay);
      delay = window.setTimeout(() => { queued.add(start); drain(); }, 75);
    };
    // Virtualized tiles already have a small render window. The notification
    // column can hold hundreds of off-screen rows, including folded groups.
    const observer = observe && typeof IntersectionObserver !== "undefined"
      ? new IntersectionObserver(entries => {
          if (disposed) return;
          if (entries.at(-1)?.isIntersecting) schedule();
          else {
            window.clearTimeout(delay);
            queued.delete(start);
          }
        }, { rootMargin: "100px" })
      : undefined;
    if (observer) observer.observe(image);
    else schedule();
    return () => {
      disposed = true;
      observer?.disconnect();
      window.clearTimeout(delay);
      queued.delete(start);
      image.onload = image.onerror = null;
      image.removeAttribute("src");
      release();
    };
  }, [url, onFailed, observe]);
  return <img ref={ref} className={className} decoding="async" draggable={false} alt="" />;
}
