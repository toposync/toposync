import { fetchToposync } from "@toposync/plugin-api";
import { throwIfAborted } from "./inflight";

export async function fileExists(path: string, signal?: AbortSignal): Promise<boolean> {
  throwIfAborted(signal);
  const response = await fetchToposync(`/api/files/exists?path=${encodeURIComponent(path)}`, { signal });
  if (!response.ok) throw new Error(`Failed to check ${path}: ${response.status}`);
  throwIfAborted(signal);
  const data: { exists?: unknown } | null = await response.json();
  // Only a confirmed miss allows a fresh capture and upload.
  if (typeof data?.exists !== "boolean") throw new Error("Invalid file status");
  return data.exists;
}
