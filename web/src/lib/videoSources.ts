import { own } from "./lookup";
import { PERCEPTION_ERRORS } from "./labels";

/** Video source selection: GET /dashboard/video-sources and POST /dashboard/video-source. */

export type SourceKind = "camera" | "file" | "http";

export interface VideoSource {
  id: string;
  kind: SourceKind;
  value: number | string;
  label: string;
}

export interface SourceList {
  reachable: boolean;
  current_id: string | null;
  sources: VideoSource[];
  error: string | null;
  /** A switch is queued or running in perception, whoever asked for it; switching_to is its target. */
  switching: boolean;
  switching_to: string | null;
}

export interface SourceSwitch {
  reachable: boolean;
  ok: boolean;
  current_id: string | null;
  error: string | null;
}

/** The camera board's source: the service's relay of the board's stream, the same one the camera board preview shows. */
export const CAMERA_BOARD_SOURCE = "device-camera";

export const KIND_LABELS: Record<SourceKind, string> = { camera: "摄像头", file: "文件回放", http: "网络流" };

const KINDS = new Set<string>(["camera", "file", "http"]);

/** Reads a list response defensively: entries without an id, a known kind or a label are dropped. */
export function parseSourceList(raw: unknown): SourceList {
  const body = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const sources = (Array.isArray(body.sources) ? body.sources : [])
    .filter((item): item is Record<string, unknown> => !!item && typeof item === "object")
    .filter((item) => typeof item.id === "string" && typeof item.kind === "string" && KINDS.has(item.kind))
    .map((item) => ({
      id: item.id as string,
      kind: item.kind as SourceKind,
      value: typeof item.value === "number" || typeof item.value === "string" ? item.value : "",
      label: typeof item.label === "string" && item.label ? item.label : (item.id as string),
    }));
  return {
    reachable: body.reachable === true,
    current_id: typeof body.current_id === "string" ? body.current_id : null,
    sources,
    error: typeof body.error === "string" ? body.error : null,
    switching: body.switching === true,
    switching_to: typeof body.switching_to === "string" ? body.switching_to : null,
  };
}

/** Name of the source a list says it is switching to, for 「切换中…（名称）」. */
export function switchingLabel(list: SourceList | null): string | null {
  if (!list?.switching) return null;
  const target = list.sources.find((source) => source.id === list.switching_to);
  return target ? target.label : list.switching_to ?? "新视频源";
}

/**
 * After a failed or timed-out switch the page keeps showing the reason. Once the list shows the switch is over
 * (not switching) and the current source differs from the one current at the failure, the switch did finish
 * late: the message goes, and the page follows the list.
 */
export function switchSettled(list: SourceList | null, currentAtFailure: string | null): boolean {
  return !!list && list.reachable && !list.switching && list.current_id !== null && list.current_id !== currentAtFailure;
}

/** Option text: the service's label (shown as given, never rebuilt from the value) and the kind. */
export const optionText = (source: VideoSource) => `${source.label}（${own(KIND_LABELS, source.kind)}）`;

// Messages for errors from the service. switch_timeout uses the contract's wording verbatim.
const ERROR_TEXT: Record<string, string> = {
  ...PERCEPTION_ERRORS,
  unknown_source: "感知程序不认识这个视频源",
  source_busy: "视频源正忙，没有切换",
  source_open_failed: "新视频源打不开，已保留原来的源",
  source_restore_failed: "新视频源打不开，原来的源也没能恢复",
  invalid_source_request: "切换请求无效",
  switch_timeout: "可能仍在切换，请刷新清单确认",
};

export const errorText = (code: string | null) => (code ? `${own(ERROR_TEXT, code) ?? "切换失败"}（${code}）` : "切换失败");

/**
 * No control port configured (the default without managed perception): switching is not set up at all, so the page
 * shows one quiet line instead of a disabled selector repeating the error.
 */
export const switchingUnconfigured = (list: SourceList | null) => !!list && !list.reachable && list.error === "perception_unconfigured";

/** Whether the selector can be used, and the reason shown when it cannot. */
export function selectorState(list: SourceList | null, loadError: string | null): { disabled: boolean; reason: string | null } {
  if (loadError) return { disabled: true, reason: `读取视频源失败：${loadError}` };
  if (!list) return { disabled: true, reason: "读取视频源…" };
  if (!list.reachable) return { disabled: true, reason: list.error ? errorText(list.error) : "感知程序不可达" };
  if (list.switching) return { disabled: true, reason: `切换中…（${switchingLabel(list)}）` };
  if (list.sources.length <= 1) return { disabled: true, reason: list.sources.length ? "只有一个视频源" : "没有可用的视频源" };
  return { disabled: false, reason: null };
}

/**
 * Outcome of a switch. The selection always follows the service: on success the page shows the returned current
 * source; any failure (including a timeout or a failed request) keeps the previous one, shows the reason in place
 * and fetches the list again, which then decides what is selected.
 */
export function switchOutcome(result: SourceSwitch | null, requestError: string | null):
  { ok: boolean; message: string | null; refetch: boolean } {
  if (requestError !== null) return { ok: false, message: `切换请求失败：${requestError}`, refetch: true };
  if (result && result.ok && result.reachable) return { ok: true, message: null, refetch: true };
  return { ok: false, message: errorText(result?.error ?? null), refetch: true };
}

/** A replay is running when the snapshot says so; without a replay flag, when the current source is a file. */
export function isReplay(perception: Record<string, unknown> | null | undefined): boolean {
  if (!perception) return false;
  // An explicit replay flag decides; the source kind is only the fallback when the flag is missing.
  if (typeof perception.replay === "boolean") return perception.replay;
  return perception.source_kind === "file";
}
