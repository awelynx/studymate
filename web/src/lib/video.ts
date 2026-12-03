import type { PreviewStatus } from "../api/types";

export type VideoState = "unconfigured" | "unreachable" | "connecting" | "live" | "stalled" | "unknown" | "blocked";

/**
 * Preview state from the configured address, the agent's /dashboard/preview-status answer (null before the first
 * answer or when the endpoint fails) and the img element's own load and error events. The status endpoint wins:
 * an MJPEG img keeps its last frame and fires no error when the stream stops, so only the status sees a stall.
 */
export function videoState(input: {
  url: string | null; status: PreviewStatus | null; imgFailed: boolean; imgLoaded: boolean; statusError?: string | null;
  /** Managed perception is not running, so there is no preview to show whatever the img last received. */
  perceptionBlocks?: boolean;
}): VideoState {
  const { url, status, imgFailed, imgLoaded, statusError, perceptionBlocks } = input;
  if (!url || status?.configured === false) return "unconfigured";
  if (perceptionBlocks) return "blocked";
  // Without a status answer a loaded img cannot tell live from stalled; say so instead of claiming 「已接入」.
  if (statusError) return "unknown";
  if (status && !status.reachable) return "unreachable";
  if (status?.stalled) return "stalled";
  if (imgFailed) return "unreachable";
  return imgLoaded ? "live" : "connecting";
}

export const VIDEO_STATE_TEXT: Record<VideoState, string> = {
  unconfigured: "未配置", unreachable: "预览不可达", connecting: "连接中…", live: "已接入", stalled: "画面已停住",
  unknown: "状态未知", blocked: "预览不可用",
};

/**
 * Address for the n-th mount of the preview img. Remounting with the same URL lets the browser reuse a stalled
 * multipart connection, so retries add a counter parameter; the first mount uses the configured address as is.
 */
export function previewSrc(url: string, attempt: number): string {
  if (attempt <= 0) return url;
  try {
    const parsed = new URL(url, window.location.href);
    parsed.searchParams.set("dashboard_retry", String(attempt));
    return parsed.toString();
  } catch {
    return url;
  }
}
