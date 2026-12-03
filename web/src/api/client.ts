import type {
  DashboardConfig, DecisionRecord, Health, InputEventPage, PreviewStatus, ProbeInput, ProbeOptions, ProfileEntry, ProfileVersion,
  ProfileVersionInfo,
  ProposalResult, RecordID, SessionRecord, SessionResult, Snapshot, StartInput, StreamEvent, TurnID,
} from "./types";
import type { SourceSwitch } from "../lib/videoSources";
import type { Enrollment, PerceptionStatus } from "../lib/perception";

export class ApiError extends Error {
  constructor(
    readonly method: string,
    readonly path: string,
    readonly status: number | null,
    readonly detail: string,
  ) {
    super(status === null ? `${method} ${path} 请求失败：${detail}` : `${method} ${path} 返回 ${status}：${detail}`);
  }
}

async function detailOf(response: Response): Promise<string> {
  const text = await response.text().catch(() => "");
  try {
    const body = JSON.parse(text) as { detail?: unknown };
    if (typeof body.detail === "string") return body.detail;
    if (body.detail !== undefined) return JSON.stringify(body.detail);
  } catch {
    // Fall through to the raw text.
  }
  return text.slice(0, 300) || response.statusText || "无响应内容";
}

export async function request(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(path, {
      method,
      signal,
      headers: body === undefined ? undefined : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (error) {
    if ((error as Error).name === "AbortError") throw error;
    throw new ApiError(method, path, null, (error as Error).message || "网络错误");
  }
  if (!response.ok) throw new ApiError(method, path, response.status, await detailOf(response));
  return response;
}

async function json<T>(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await request(method, path, body, signal);
  return (await response.json()) as T;
}

const enc = encodeURIComponent;

export const api = {
  health: () => json<Health>("GET", "/health"),
  state: () => json<Snapshot>("GET", "/state"),
  decisions: (sessionId?: string) =>
    json<DecisionRecord[]>("GET", sessionId ? `/decisions?session_id=${enc(sessionId)}` : "/decisions"),
  dashboardConfig: () => json<DashboardConfig>("GET", "/dashboard/config"),
  previewStatus: () => json<PreviewStatus>("GET", "/dashboard/preview-status"),
  perceptionStatus: () => json<PerceptionStatus>("GET", "/dashboard/perception-status"),
  restartPerception: () => json<PerceptionStatus>("POST", "/dashboard/perception/restart"),
  enrollPerception: () => json<Enrollment>("POST", "/dashboard/perception/enroll"),
  videoSources: () => json<unknown>("GET", "/dashboard/video-sources"),
  /** Shape not final; read only through lib/devices.ts adaptDevices. */
  devices: () => json<unknown>("GET", "/dashboard/devices"),
  /** Shape not final; read only through lib/actions.ts adaptActionPage. */
  actions: (query: Record<string, string | number | null | undefined> = {}, signal?: AbortSignal) => {
    const search = qs(query);
    return json<unknown>("GET", search ? `/dashboard/actions?${search}` : "/dashboard/actions", undefined, signal);
  },
  /** Moves the real board. Only the manual-trigger block on the devices page calls this. */
  /** `body` from lib/actions.ts triggerBody: { target } and, once the service accepts it, request_id. */
  triggerAction: (body: Record<string, string>, signal?: AbortSignal) => json<unknown>("POST", "/dashboard/actions/test", body, signal),
  switchVideoSource: (id: string) => json<SourceSwitch>("POST", "/dashboard/video-source", { id }),
  session: (action: string, payload?: StartInput) =>
    json<SessionResult>("POST", action === "start" ? "/sessions/start" : `/sessions/${action}`, payload),
  feedback: (decisionId: string, response: "accept" | "wait") =>
    json<RecordID>("POST", "/feedback", { response, decision_id: decisionId }),
  answerProbe: (probeId: string, answer: ProbeInput) =>
    json<RecordID>("POST", `/probes/${enc(probeId)}/answer`, answer),
  records: (day: string) => json<SessionRecord[]>("GET", `/records?day=${enc(day)}`),
  record: (sessionId: string) => json<SessionRecord>("GET", `/records/${enc(sessionId)}`),
  profile: () => json<ProfileEntry[]>("GET", "/profile"),
  profileVersion: (version: string) => json<ProfileVersion>("GET", `/profile/versions/${enc(version)}`),
  editProfile: (entryId: string, text: string) =>
    json<ProposalResult>("PATCH", `/profile/${enc(entryId)}`, { text }),
  deleteProfile: (entryId: string) => json<ProposalResult>("DELETE", `/profile/${enc(entryId)}`),
  /** Push-to-talk on the service computer's microphone. Only the hold-to-talk control calls these. */
  voiceTurnStart: (signal?: AbortSignal) => json<{ voice_turn_id: string }>("POST", "/voice/turn/start", undefined, signal),
  voiceTurnStop: (voiceTurnId: string | undefined, signal?: AbortSignal) =>
    json<{ voice_turn_id: string }>("POST", "/voice/turn/stop", voiceTurnId ? { voice_turn_id: voiceTurnId } : undefined, signal),
  /** The round in progress or null; shape read only through lib/voiceDialogue.ts adaptTurnSnapshot. */
  voiceTurn: (signal?: AbortSignal) => json<unknown>("GET", "/voice/turn", undefined, signal),
  /** Wake word on or off; shape read only through lib/voiceDialogue.ts WakeSwitch. Only the wake switch calls this. */
  voiceWake: (enabled: boolean, signal?: AbortSignal) => json<unknown>("POST", "/voice/wake", { enabled }, signal),
  chatHistory: () => json<StreamEvent[]>("GET", "/chat/history"),
  cancelTurn: (turnId: number) => json<TurnID>("POST", `/chat/turns/${turnId}/cancel`),
  profileVersions: () => json<ProfileVersionInfo[]>("GET", "/profile/versions"),
  probeOptions: () => json<ProbeOptions>("GET", "/probes/options"),
  inputEvents: (query: Record<string, string | number | null | undefined>) => json<InputEventPage>("GET", `/events?${qs(query)}`),
  environment: (query: Record<string, string | number | null | undefined>) =>
    json<InputEventPage>("GET", `/events/environment?${qs(query)}`),
};

function qs(query: Record<string, string | number | null | undefined>): string {
  return Object.entries(query)
    .filter(([, value]) => value !== null && value !== undefined && value !== "")
    .map(([key, value]) => `${enc(key)}=${enc(String(value))}`)
    .join("&");
}
