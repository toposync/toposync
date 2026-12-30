import { useRef, type MouseEvent } from "react";

// Touch browsers can send two single clicks without a dblclick. Keep this
// independent of network latency and let keyboard activations through.
export function useRepeatedPress() {
  const previous = useRef<{ button: HTMLButtonElement; at: number }>();
  return ({ currentTarget, detail, timeStamp }: MouseEvent<HTMLButtonElement>) => {
    const last = previous.current;
    previous.current = detail > 0 ? { button: currentTarget, at: timeStamp } : undefined;
    return detail > 0 && last?.button === currentTarget && timeStamp - last.at <= 450;
  };
}
