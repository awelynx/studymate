// Mirrors src/studymate/agent/service_types.py. Keep optional anything the service may omit.

export type Mode = "baseline" | "live";
export type SourceKind = "simulated" | "http" | "file";
export type DataOrigin = "real" | "simulated";
export type StableState = "engaged" | "pause" | "away" | "unknown";

export interface SlotHealth {
  source: SourceKind;
  data_origin: DataOrigin | null;
}

export interface SourceHealth {
  last_received_ms: number;
  invalid_count: number;
  // null for sources without a slot (session commands) or before the service knows how they connect.
  slot?: string | null;
  source_type?: SourceKind | null;
  data_origin?: DataOrigin | null;
}

export interface Health {
  mode: string;
  /** focus or buddy; absent from services older than the interaction-mode contract. Read through lib/interactionMode.ts. */
  interaction_mode?: string;
  /** The last real switch `{source, ts_ms, seq}`, null before any; read through lib/interactionMode.ts applyHealth. */
  interaction_mode_last_change?: unknown;
  model_backend: string;
  model: string | null;
  model_fallback_reason: string | null;
  config_version: string;
  /** standard or demo; absent from older services (read as standard). Read through lib/demo.ts. */
  config_profile?: string;
  /** Values the demo profile changes; empty for standard. Read through lib/demo.ts adaptDifferences. */
  config_differences?: unknown;
  profile_version: string | null;
  sources: Record<string, SourceHealth>;
  slots: Record<string, SlotHealth>;
  tick_error: string | null;
  /** Validity of personal signals and environment readings, in seconds, from the active configuration. */
  signal_seconds?: number;
  valid_seconds?: number;
  /** Last seq the service assigned on /events/stream; 0 for an empty log. Same value as `seq` (compatibility). */
  latest_event_seq?: number;
  /** Service generation; seqs only compare within one epoch. Read through lib/epoch.ts. */
  epoch?: string;
  /** Last seq the service assigned, in `epoch`. */
  seq?: number;
  /** Service clock (Unix ms) when this snapshot was taken; ages are `now_ms − ts_ms`, never the browser's Date. */
  now_ms?: number;
  decision_backend?: string | null;
  decision_model_version?: string | null;
  decision_fallback_reason?: string | null;
  /** Spoken reminders and input; read only through lib/voice.ts voiceHealthView. */
  voice?: unknown;
  /** Whether replay suggests retraining the base model; read through lib/decisionModel.ts retrainOf. */
  base_retrain_suggested?: boolean;
  base_retrain_reasons?: unknown;
}

/** `state` is an open dict built by Memory.snapshot / current_state. */
export type StateValues = Record<string, unknown>;

export interface Snapshot {
  session_id: string | null;
  started_ms?: number | null;
  phase: string | null;
  note: string | null;
  mode: Mode;
  profile_version: string | null;
  state: StateValues;
  pending_probes: string[];
  slots: Record<string, SlotHealth>;
}

export interface DecisionRecord {
  decision_id: string;
  session_id: string;
  ts_ms: number;
  mode: string;
  /** Interaction mode when the decision was made (focus / buddy); null for older records. */
  interaction_mode?: string | null;
  candidate: string;
  action: string;
  variant: string | null;
  score: number | null;
  rule: string | null;
  benefit: number | null;
  acceptance_probability: number | null;
  config_version: string;
  /** Profile in force when the decision was made; absent on older SSE events (read as standard). */
  config_profile?: string;
  snapshot: Record<string, unknown>;
  reason: string;
  emitted: boolean;
  contains_simulated_data: boolean;
  /** Set when the decision's inputs include replayed (file) perception data. */
  contains_replay_data?: boolean;
  backend?: string | null;
  model_version?: string | null;
  probabilities?: Record<string, number> | null;
  /** Base and personalized five-action probabilities and the adapter's part; read through lib/decisionModel.ts. */
  base_probabilities?: Record<string, number> | null;
  personalized_probabilities?: Record<string, number> | null;
  personalization?: unknown;
  hard_rule?: string | null;
  feedback_answered?: boolean;
  feedback?: string | null;
  feedback_ts_ms?: number | null;
  /** panel or voice; null while unanswered; absent on records from older services. */
  feedback_source?: string | null;
  /** Spoken feedback only: words recognized and speech duration (ms); null for panel feedback and older records. */
  feedback_word_count?: number | null;
  feedback_speech_ms?: number | null;
  /** Channels of the decision's action groups; read through lib/outputs.ts. Empty arrays for older records. */
  planned_outputs?: unknown;
  delivered_outputs?: unknown;
  suppressed_outputs?: unknown;
}

export type StreamKind =
  | "state" | "decision" | "session_record" | "chat_start" | "chat_text" | "chat_tool_call"
  | "chat_tool_result" | "chat_end" | "chat_error" | "chat_cancel" | "perception_status" | "enrollment_result" | "device_status"
  | "action_result" | "voice_window" | "voice_turn" | "voice_wake" | "voice_conversation" | "voice_transcript"
  | "interaction_mode_changed" | "tap" | "voice_changed" | "voice_effect_changed" | "action_group" | "exploration" | "decision_model_changed";

export interface StreamEvent {
  /** Service generation of this frame; absent from older services and from events the page made up. */
  epoch?: string;
  seq: number;
  ts_ms: number;
  kind: StreamKind | string;
  turn_id: number | null;
  data: Record<string, unknown>;
}

export interface RecordID { record_id: string }
export interface SessionResult extends RecordID { session_id: string | null }
export interface TurnID { turn_id: number }

export interface StartInput {
  goal_minutes?: number | null;
  goal_category?: string | null;
  note?: string | null;
}

export interface ProbeInput {
  activity: string | null;
  energy: string | null;
  suitability: string | null;
}

export type ProfileCategory = "habit" | "preference" | "fact";

export interface ProfileEntry {
  entry_id: string;
  text: string;
  category: ProfileCategory;
  evidence: string[];
  sample_count: number;
  /** English text; null for older entries and frozen versions without one. English views prefer it when non-empty. */
  text_en?: string | null;
  source: "consolidation" | "chat" | "user";
  status: "active" | "watching" | "retired";
  created_ms: number;
  updated_ms: number;
}

export interface ProfileVersion {
  version: string;
  session_id: string | null;
  cutoff_ms: number;
  entries: ProfileEntry[];
}

export interface ProposalResult {
  proposal_id: string;
  entry_id: string | null;
  status: "accepted" | "rejected";
  reason: string | null;
  /** What an accepted proposal did; null when rejected and on older proposals. */
  action?: "created" | "updated" | "unchanged" | "retired" | null;
}

export interface SessionTime {
  effective_ms: number;
  break_count: number;
  break_ms: number;
  state_proportions: Record<string, number>;
  state_changes: number;
}

export interface SessionEnvironment {
  co2_mean_ppm: number | null;
  co2_peak_ppm: number | null;
  co2_change_ppm: number | null;
  temperature_range_c: [number, number] | null;
  humidity_range_pct: [number, number] | null;
  missing_ms: number;
}

export interface ConsolidationRecord {
  session_id: string;
  created_ms: number;
  effective_ms: number;
  statistics: { time: SessionTime; environment: SessionEnvironment };
  summary: string;
  /** English summary; null on older and skipped records (and missing from older SSE events). English views prefer it. */
  summary_en?: string | null;
  method: "model" | "template" | "skipped";
  error: string | null;
  model_elapsed_ms: number | null;
  contains_simulated_data: boolean;
  contains_replay_data?: boolean;
  config_profile?: string;
}

export interface SessionProbe {
  probe_id: string;
  prompted_ms: number;
  answered_ms: number | null;
  status: string;
  activity: string | null;
  energy: string | null;
  suitability: string | null;
}

export interface SessionQuality {
  online_proportions: Record<string, number>;
  invalid_counts: Record<string, number>;
  unmapped_counts: Record<string, number>;
}

export interface SessionRecord {
  session_id: string;
  started_ms: number;
  ended_ms: number;
  timezone: string;
  goal_minutes: number | null;
  note: string | null;
  mode: Mode;
  data_origin: "real" | "simulated" | "mixed";
  contains_simulated_data: boolean;
  contains_replay_data?: boolean;
  time: SessionTime;
  environment: SessionEnvironment;
  decisions: DecisionRecord[];
  probes: SessionProbe[];
  summary: ConsolidationRecord | null;
  profile_proposals: ProposalResult[];
  config_version: string;
  /** demo once the session used the demo profile at any point; absent from older services. */
  config_profile?: string;
  profile_version: string;
  quality: SessionQuality;
}

export interface DashboardConfig {
  video_preview_url: string | null;
  /** Ordered {target, kind} list of the manual 「整组提醒」; read only through lib/actions.ts manualGroupOf. */
  manual_group?: unknown;
  manual_actions_configured?: boolean;
}

export interface AccelerationReading {
  status: "valid" | "warming_up" | "unavailable";
  axes_g: [number, number, number] | null;
}

/** GET /dashboard/preview-status: the agent asks the preview server how old its latest frame is. */
export interface PreviewStatus {
  configured: boolean;
  reachable: boolean;
  last_frame_ms: number | null;
  age_ms: number | null;
  stalled: boolean;
}

export interface ProbeOptions {
  activity: string[];
  energy: string[];
  suitability: string[];
  questions?: { key: string; title: string }[];
  option_labels?: Record<string, string>;
}

export interface ProfileVersionInfo {
  version: string;
  session_id: string | null;
  cutoff_ms: number;
  frozen: boolean;
}

/** A raw input row from GET /events or GET /events/environment. */
export interface InputEvent {
  seq: number;
  event_id: string;
  type: string;
  source: string;
  ts_ms: number;
  received_ms: number;
  applied_ms: number | null;
  data_origin: DataOrigin | null;
  payload: Record<string, unknown>;
}

export interface InputEventPage {
  events: InputEvent[];
  order: "seq" | "time";
  next_before: number | null;
  next_before_seq: number | null;
}
