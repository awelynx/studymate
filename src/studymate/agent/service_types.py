from __future__ import annotations

from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, JsonValue, RootModel, SecretStr, field_validator, model_validator

from .action_types import (
    ActionGroup, ActionName, ActionRecord, DisplayParams, InteractionMode, InteractionModeSource, OutputAudit,
    ReminderName, default_action_map,
)
from .exploration import EXPLORATION, QUESTION
from .probe_options import ACTIVITIES, ENERGIES, SUITABILITIES


MANAGED_SNAPSHOT = "data/local/perception-managed.json"
ConversationEngineName = Literal["local", "openai_realtime"]
RealtimeVoice = Literal["alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer", "verse", "marin", "cedar"]
VoiceEffectPreset = Literal["off", "light", "medium", "strong"]
PerceptionState = Literal[
    "disabled", "starting", "running", "needs_enrollment", "camera_denied", "failed", "stopped",
]
CalibrationState = Literal["ready", "missing", "source_mismatch", "fallback"]
ConfigProfile = Literal["standard", "demo"]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class InteractionModeChange(Payload):
    interaction_mode: InteractionMode
    source: InteractionModeSource = "panel"


class EventCursor(Payload):
    epoch: str
    seq: int = Field(ge=0)


class InteractionModeResult(InteractionModeChange, EventCursor):
    changed: bool


class InteractionModeLastChange(Payload):
    source: InteractionModeSource
    ts_ms: int
    seq: int = Field(gt=0)


class TapEvent(Payload):
    tap_id: str
    kind: Literal["single", "double"]
    ts_ms: int = Field(ge=0)
    device_ms: int = Field(ge=0)
    effect: Literal["conversation_start", "conversation_stop", "mode_switch", "ignored"]
    conversation_id: str | None = None
    target_mode: InteractionMode | None = None
    reason: str | None = None


class ServiceSettings(Payload):
    port: int = Field(default=8710, ge=1, le=65535)
    config_profile: ConfigProfile = "standard"
    agent: dict[Literal["state", "environment", "policy", "probes"], dict[str, int | float]] = Field(default_factory=dict)
    model: str | None = None
    reasoning_effort: str = "low"
    model_timeout_seconds: float = Field(default=120, gt=0)
    model_stderr_lines: int = Field(default=5, ge=0)
    retained_turns: int = Field(default=12, ge=1)
    chat_summary_max_chars: int = Field(default=1500, ge=1)
    max_tool_rounds: int = Field(default=6, ge=0)
    max_profile_entries: int = Field(default=30, ge=1, le=30)
    max_profile_context_chars: int = Field(default=1500, ge=2, le=1500)
    consolidation_min_minutes: float = Field(default=5, gt=0)
    default_goal_minutes: float = Field(default=45, ge=1 / 60_000)
    decision_model_dir: str = "models/decision"
    exploration_margin_threshold: float | None = Field(default=None, gt=0, le=1)
    history_context_fields: list[Literal["state", "load", "co2_high", "co2_rising", "at_goal"]] = Field(
        default_factory=lambda: ["at_goal"],
    )
    timezone: str | None = None
    stream_heartbeat_seconds: float | None = Field(default=15, gt=0)
    shutdown_grace_seconds: float = Field(default=2, ge=0)
    personal_source: Literal["simulated", "http", "file", "disabled"] = "simulated"
    environment_source: Literal["simulated", "http", "device"] = "simulated"
    main_url: str | None = "http://studymate-feather.local"
    main_action_token: SecretStr | None = Field(default=None, repr=False, exclude=True)
    action_map: dict[ReminderName, ActionGroup] = Field(default_factory=default_action_map)
    voice_enabled: bool = False
    voice_name: str = Field(default="雷塞", min_length=1)
    voice_input: Literal["none", "mac", "board"] = "none"
    voice_board_agc: bool = True
    voice_llm: Literal["none", "ollama", "openai_realtime"] = "none"
    voice_provider: Literal["voicestudio", "openai", "kokoro"] = "voicestudio"
    voice_kokoro_voice: str = Field(default="af_heart", min_length=1)
    voice_kokoro_model_dir: str = Field(default="data/local/voice/models/kokoro-multi-lang-v1_0", min_length=1)
    voice_realtime_model: str = Field(default="gpt-realtime-2.1-mini", min_length=1)
    voice_realtime_voice: RealtimeVoice = "marin"
    voice_realtime_input: Literal["audio", "text"] = "audio"
    voice_cloud_daily_usd_cap: float = Field(default=2, ge=0, allow_inf_nan=False)
    voice_conversation_engine: ConversationEngineName = "local"
    voice_intent_model_dir: str = Field(default="data/local/voice/models/all-MiniLM-L6-v2", min_length=1)
    voice_intent_threshold: float = Field(default=0.72, ge=0, le=1)
    voice_intent_margin: float = Field(default=0.12, ge=0, le=1)
    voice_conversation_history_max_chars: int = Field(default=8000, ge=0)
    voice_conversation_voicestudio_steps: int | None = Field(default=None, gt=0)
    voice_conversation_first_sentence_words: int | None = Field(default=None, ge=1, le=15)
    voice_conversation_idle_s: float = Field(default=60, gt=0)
    voice_conversation_max_s: float = Field(default=600, gt=0)
    voice_conversation_echo_guard_ms: int = Field(default=400, ge=0)
    voice_conversation_preroll_ms: int = Field(default=600, ge=0, le=2000)
    voice_conversation_vad_silence_ms: int = Field(default=700, ge=1, le=2000)
    voice_conversation_tail_ms: int = Field(default=200, ge=0, le=1000)
    voice_wake: Literal["none", "local"] = "none"
    voice_wake_phrase: str = Field(default="hey minion", min_length=1)
    voice_llm_model: str = Field(default="qwen3.5:9b", min_length=1)
    voice_llm_url: str = "http://127.0.0.1:11434"
    voice_steps: int = Field(default=16, gt=0)
    voice_dialogue_steps: int = Field(default=8, gt=0)
    voice_voicestudio_words_per_second: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    voice_effect_preset: VoiceEffectPreset = "off"
    voice_effect_pitch_semitones: float | None = Field(default=None, ge=-12, le=12)
    voice_effect_formant_ratio: float | None = Field(default=None, ge=0.8, le=1.3)
    voice_effect_speed: float = Field(default=1, ge=1, le=1.15)
    voice_ambient_ms: int = Field(default=300, ge=0, lt=6000)
    voice_ambient_speech_ms: int = Field(default=250, ge=1, le=6000)
    voice_vad_model: str = Field(default="data/local/voice/models/silero_vad.onnx", min_length=1)
    voice_vad_threshold: float = Field(default=0.25, gt=0, lt=1)
    voice_vad_min_speech_ms: int = Field(default=32, ge=1, le=1000)
    voice_vad_min_silence_ms: int = Field(default=480, ge=1, le=2000)
    voice_max_words: int = Field(default=8, ge=1)
    voice_max_speech_ms: int = Field(default=4000, ge=30, le=6000)
    voice_single_word_max_words: int = Field(default=4, ge=1)
    voice_volume: float = Field(default=0.6, ge=0, le=1)
    chime_volume: float = Field(default=0.2, ge=0, le=1)
    camera_url: str | None = "http://studymate-xiao.local:8080"
    perception_managed: bool = False
    perception_uncalibrated_fallback: bool = True
    perception_uncalibrated_idle_seconds: float = Field(default=20.0, gt=0)
    perception_source: str = Field(default="camera:0", min_length=1)
    perception_port: int = Field(default=8765, ge=1, le=65535)
    perception_file: str | None = None
    perception_control_port: int | None = Field(default=None, ge=1, le=65535)
    video_source_switch_timeout_seconds: float = Field(default=5, gt=0)
    video_preview_url: str | None = None
    video_preview_stall_seconds: float = Field(default=3, gt=0)
    simulation_environment_period_minutes: float = Field(default=30, gt=0)
    simulation_environment_interval_seconds: float = Field(default=60, ge=0.001)
    simulation_co2_base_ppm: float = Field(default=650, ge=0)
    simulation_co2_swing_ppm: float | None = Field(default=None, ge=0)
    simulation_temperature_base_c: float = 22.5
    simulation_temperature_swing_c: float = 1
    simulation_humidity_base_pct: float = Field(default=45, ge=0, le=100)
    simulation_humidity_swing_pct: float = Field(default=5, ge=0, le=100)

    @field_validator("voice_llm_url")
    @classmethod
    def local_voice_model(cls, value):
        url = urlsplit(value)
        if (url.scheme not in ("http", "https") or url.hostname not in ("127.0.0.1", "::1", "localhost")
                or url.username or url.password or url.path not in ("", "/") or url.query or url.fragment):
            raise ValueError("voice_llm_url must be a loopback HTTP origin")
        return value.rstrip("/")

    @field_validator("action_map")
    @classmethod
    def add_action_defaults(cls, value):
        return default_action_map() | value

    @model_validator(mode="after")
    def configure_exploration_action(self):
        if self.exploration_margin_threshold is not None and self.config_profile == "standard":
            self.action_map[EXPLORATION] = ActionGroup(
                display=DisplayParams(lines=["Break or", "fresh air?"]), voice=QUESTION,
            )
        return self

    @field_validator("main_url", "camera_url")
    @classmethod
    def device_url(cls, value):
        if value is not None:
            parts = urlsplit(value)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0:
                raise ValueError("device URL must be HTTP or HTTPS with a host and valid port")
        return value

    @model_validator(mode="after")
    def derive_managed_perception(self):
        if self.perception_managed:
            defaults = {
                "personal_source": "file",
                "perception_file": MANAGED_SNAPSHOT,
                "video_preview_url": f"http://127.0.0.1:{self.perception_port}/preview.mjpg",
                "perception_control_port": self.perception_port,
            }
            for field, required in defaults.items():
                value = getattr(self, field)
                compatible = value == required
                if field == "perception_file" and value is not None:
                    compatible = Path(value).resolve() == Path(required).resolve()
                if field in self.model_fields_set and not compatible:
                    raise ValueError(f"{field} conflicts with perception_managed=true (expected {required!r})")
                if field not in self.model_fields_set:
                    object.__setattr__(self, field, required)
        return self

    def without_perception(self):
        return self.model_copy(update={
            "perception_managed": False, "personal_source": "disabled", "perception_file": None,
            "video_preview_url": None, "perception_control_port": None,
        })


class PerceptionEnrollment(Payload):
    enrolled_ms: int = Field(gt=0)
    sample_count: int = Field(gt=0)


class EnrollmentAttempt(Payload):
    enrollment_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    outcome: Literal["saved", "no_qualified_frames", "save_failed", "cancelled"]
    at_ms: int = Field(ge=0)


class PendingEnrollment(Payload):
    enrollment_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    started_ms: int = Field(ge=0)


class EnrollmentResult(EnrollmentAttempt):
    enrolled_ms: int | None = Field(default=None, gt=0)
    sample_count: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def saved_metadata(self):
        if self.outcome == "saved":
            if self.enrolled_ms is None or self.sample_count is None:
                raise ValueError("saved enrollment requires metadata")
        elif self.enrolled_ms is not None or self.sample_count is not None:
            raise ValueError("only saved enrollments include metadata")
        return self


class PerceptionStatus(Payload):
    managed: bool
    status: PerceptionState
    reason: str | None = None
    calibration: CalibrationState | None = None
    source_id: str | None = None
    started_ms: int | None = None
    enrolled: bool = False
    enrollment: PerceptionEnrollment | None = None
    last_enrollment: EnrollmentAttempt | None = None
    pending_enrollment: PendingEnrollment | None = None
    restarts: int = 0
    last_exit_code: int | None = None
    hint: str


class PerceptionStatusSnapshot(PerceptionStatus):
    server_now_ms: int
    epoch: str


class IngestEvent(RootModel[JsonValue]):
    """Raw event passed through the same validator used by JSONL and sm run."""


class IngestResult(Payload):
    index: int
    status: Literal["accepted", "duplicate", "invalid"]
    reason: str | None = None


class IngestBatch(Payload):
    events: list[IngestEvent]


class BatchResult(Payload):
    results: list[IngestResult]


EVENT_PAGE_LIMIT = 1000
EventOrder = Literal["seq", "time"]


class InputEventRecord(Payload):
    seq: int
    event_id: str
    type: str
    source: str
    ts_ms: int
    received_ms: int | None
    applied_ms: int | None
    data_origin: Literal["real", "simulated"]
    payload: dict[str, Any]


class InputEventPage(Payload):
    events: list[InputEventRecord]
    order: EventOrder
    next_before: int | None
    next_before_seq: int | None


class Origin(Payload):
    data_origin: Literal["real", "simulated"] = "real"


class StartInput(Origin):
    goal_minutes: float | None = None
    goal_category: str | None = None
    note: str | None = None


class RecordID(Payload):
    record_id: str


class SessionResult(RecordID):
    session_id: str | None


class FeedbackInput(Payload):
    response: Literal["accept", "wait", "state"]
    decision_id: str | None = None
    correct_state: Literal["engaged", "pause", "away", "unknown"] | None = None


class ExplorationAnswer(Payload):
    answer: Literal["no", "short_rest", "ventilate"]


class ExplorationDetail(Payload):
    question: str
    options: list[Literal["short_rest", "ventilate", "no"]]
    response: Literal["yes", "no"] | None
    choice: Literal["short_rest", "ventilate"] | None


class ProbeInput(Payload):
    activity: Literal[*ACTIVITIES] | None = None
    energy: Literal[*ENERGIES] | None = None
    suitability: Literal[*SUITABILITIES] | None = None


class ProbeQuestion(Payload):
    key: Literal["activity", "energy", "suitability"]
    title: str


class ProbeOptions(Payload):
    activity: list[str]
    energy: list[str]
    suitability: list[str]
    questions: list[ProbeQuestion]
    option_labels: dict[str, str]


class Snapshot(Payload):
    session_id: str | None
    started_ms: int | None
    phase: str | None
    note: str | None
    mode: Literal["baseline", "live"]
    profile_version: str | None
    state: dict[str, Any]
    pending_probes: list[str]
    slots: dict[str, SlotHealth]
    exploration_count: int = 0


class SlotHealth(Payload):
    source: Literal["simulated", "http", "file", "disabled", "device"]
    data_origin: Literal["real", "simulated"] | None


class DecisionRecord(OutputAudit):
    decision_id: str
    session_id: str
    ts_ms: int
    mode: str
    interaction_mode: InteractionMode | None = None
    candidate: str
    action: str
    variant: str | None
    score: float | None
    rule: str | None
    benefit: float | None
    acceptance_probability: float | None
    config_version: str
    config_profile: ConfigProfile = "standard"
    snapshot: dict[str, Any]
    reason: str
    emitted: bool
    contains_simulated_data: bool
    contains_replay_data: bool = False
    backend: Literal["rules", "xgboost"] = "rules"
    model_version: str | None = None
    probabilities: dict[str, float] | None = None
    base_probabilities: dict[str, float] | None = None
    personalized_probabilities: dict[str, float] | None = None
    personalization: AdapterContribution | None = None
    contributions: dict[DecisionModelAction, DecisionActionContribution] | None = None
    model_action: str | None = None
    hard_rule: str | None = None
    input_features: list[float | str | None] | None = None
    input_feature_order: list[str] | None = None
    feature_values: dict[str, Any] | None = None
    rules_comparison: dict[str, Any] | None = None
    env_missing: bool | None = None
    message: str | None = None
    exploration: ExplorationDetail | None = None
    feedback: Literal["accept", "wait", "state"] | None = None
    feedback_answered: bool = False
    feedback_ts_ms: int | None = None
    feedback_source: Literal["panel", "voice"] | None = None
    feedback_word_count: int | None = None
    feedback_speech_ms: int | None = None
    actions: list[ActionRecord] = Field(default_factory=list)


class AdapterContribution(Payload):
    kind: Literal["linear", "tree"]
    features: list[str]
    margin_changes: dict[str, float]


DecisionModelAction = Literal["silent", "ventilate", "short_rest", "wrapup", "selfcheck"]


class DecisionContextCorrection(Payload):
    context: str
    action: DecisionModelAction
    delta_logit: float


class DecisionActionContribution(Payload):
    delta_pp: float
    corrections: list[DecisionContextCorrection]


class AdapterReplay(Payload):
    log_loss: float
    false_interruptions: int
    agreements: int
    labels: int
    silent_labels: int


class AdapterChange(Payload):
    context: str
    action: str
    delta_pp: float
    en: str
    zh: str


class AdapterChannelAcceptance(Payload):
    accepted: int
    answered: int
    acceptance_rate: float


class AdapterVersion(Payload):
    version: str
    ordinal: int = Field(ge=0)
    kind: Literal["base", "linear", "tree"]
    parent_version: str | None = None
    created_ms: int | None = None
    new_labels: int = 0
    changes: list[AdapterChange] = Field(default_factory=list)
    before: AdapterReplay | None = None
    after: AdapterReplay | None = None
    channel_acceptance: dict[str, AdapterChannelAcceptance] = Field(default_factory=dict)
    saturated: bool = False


class AdapterCandidate(Payload):
    metrics: AdapterReplay | None
    reasons: list[Literal["loss_increased", "false_interruptions_increased", "fit_failed"]]
    saturated: bool


class AdapterUpdate(Payload):
    created_ms: int
    previous_version: str
    current_version: str
    baseline: AdapterReplay
    candidates: dict[str, AdapterCandidate]
    new_labels: int
    channel_acceptance: dict[str, AdapterChannelAcceptance]
    no_improvement_streak: int
    saturation_streak: int


class AdapterVersions(Payload):
    current_version: str | None
    current_ordinal: int | None
    versions: list[AdapterVersion]
    last_update: AdapterUpdate | None


class AdapterRollbackInput(Payload):
    version: str = Field(min_length=1)
    source: Literal["panel", "cli"] = "panel"


class AdapterRollback(Payload):
    current_version: str
    ordinal: int = Field(ge=0)


class AdapterComparisonSide(Payload):
    version: str
    action: str
    variant: str | None
    rule: str | None
    base_probabilities: dict[str, float] | None
    personalized_probabilities: dict[str, float] | None


class AdapterComparison(Payload):
    decision_id: str
    left: AdapterComparisonSide
    right: AdapterComparisonSide


class StreamEvent(Payload):
    epoch: str
    seq: int
    ts_ms: int
    kind: Literal[
        "state", "decision", "session_record", "chat_start", "chat_text", "chat_tool_call",
        "chat_tool_result", "chat_end", "chat_error", "chat_cancel", "perception_status", "enrollment_result", "device_status",
        "action_result", "voice_window", "voice_turn", "voice_wake", "voice_conversation", "voice_transcript",
        "interaction_mode_changed", "tap", "voice_changed", "voice_effect_changed", "action_group", "exploration",
        "decision_model_changed",
    ]
    turn_id: int | None
    data: dict[str, Any]


class SourceHealth(Payload):
    last_received_ms: int
    invalid_count: int
    slot: Literal["personal", "environment"] | None = None
    source_type: Literal["simulated", "http", "file", "device"] | None = None
    data_origin: Literal["real", "simulated"] | None = None


class VoiceSelftestInput(Payload):
    volume: float = Field(default=0.15, gt=0, le=1)


class VoiceSelftestClip(Payload):
    expected: Literal["accept", "wait"]
    intent: Literal["accept", "wait", "unknown"] | None
    passed: bool
    reason: Literal["answered", "ambient", "silence", "unknown", "error"]
    word_count: int | None
    speech_ms: int
    after_playback_ms: int | None
    peak_pcm16: int
    rms_dbfs: float | None
    snr_db: float | None
    error: str | None = None


class VoiceSelftestResult(Payload):
    passed: bool
    clips: list[VoiceSelftestClip]


class ActiveVoiceTurn(Payload):
    voice_turn_id: str
    chain_id: str
    round: int
    trigger: Literal["ptt", "followup", "wake"]
    phase: str
    phase_ts_ms: int
    followup_deadline_ms: int | None


class VoiceDialogueHealth(Payload):
    backend: Literal["none", "ollama", "openai_realtime"]
    model: str | None
    available: bool
    reason: str | None
    active: ActiveVoiceTurn | None
    provider: Literal["local", "openai"]
    cloud_audio: bool
    cloud_today_estimated_usd: float | None = None
    cloud_daily_usd_cap: float | None = None


class VoiceTurnId(Payload):
    voice_turn_id: str


class WakeInput(Payload):
    enabled: bool


class WakeStatus(WakeInput):
    state: Literal["listening", "paused", "unavailable"]
    reason: str | None
    phrase: str
    today_count: int


ConversationPhase = Literal["started", "listening", "user_speaking", "thinking", "speaking"]
ConversationEnd = Literal["user_stop", "idle", "max_duration", "cost_cap", "error"]


class VoiceConversationStatus(Payload):
    active: bool
    engine: ConversationEngineName
    idle_s: float
    max_s: float
    conversation_id: str | None = None
    state: ConversationPhase | None = None
    started_ms: int | None = None


class VoiceConversationRecord(Payload):
    conversation_id: str
    engine: ConversationEngineName
    idle_s: float | None
    max_s: float | None
    started_ms: int
    ended_ms: int | None
    end_reason: ConversationEnd | None
    turn_count: int
    cost_usd_estimate: float


class VoiceConversationTurn(Payload):
    turn_id: int
    turn: int
    user_message: str
    reply: str | None
    started_ms: int
    ended_ms: int | None
    status: Literal["running", "completed", "cancelled", "error"]
    timings: dict[str, int | None] | None


class VoiceConversationPage(Payload):
    as_of_seq: int
    conversations: list[VoiceConversationRecord]


class VoiceConversationDetail(VoiceConversationRecord):
    as_of_seq: int
    turns: list[VoiceConversationTurn]


class VoiceSelectionRequest(Payload):
    provider: str = Field(min_length=1)
    voice: str = Field(min_length=1)


class VoiceSelection(Payload):
    provider: Literal["voicestudio", "kokoro", "openai"]
    voice: str = Field(min_length=1)


class VoiceOption(VoiceSelection):
    label: str
    language: str | None = None
    available: bool
    unavailable_reason: Literal[
        "model_missing", "engine_unreachable", "voice_deleted", "synthesis_failed", "cloud_engine_disabled",
    ] | None = None


class VoiceSelectionResult(VoiceOption, EventCursor):
    pass


class VoiceEffectInput(Payload):
    preset: VoiceEffectPreset


class VoiceEffectStatus(VoiceEffectInput, EventCursor):
    pass


class VoicePreviewResult(VoiceSelection):
    action_id: str
    result: Literal["ok"] = "ok"


class VoiceOptions(Payload):
    voices: list[VoiceOption]


class VoiceHealth(Payload):
    dialogue: VoiceDialogueHealth
    wake: WakeStatus
    conversation: VoiceConversationStatus
    selection: VoiceSelection
    playback_enabled: bool
    cache_ready: bool
    clips_ready: int
    clips_required: int
    input: Literal["none", "mac", "board"]
    board_mic_connected: bool | None = None
    recognition_model_ready: bool
    microphone_permission: Literal["unavailable", "not_determined", "denied", "restricted", "authorized"]
    input_reason: Literal[
        "disabled", "baseline", "loading", "unsupported_platform", "missing_voice_dependencies",
        "parakeet_cache_missing", "parakeet_load_failed", "microphone_permission_denied",
        "silero_model_missing", "silero_load_failed",
        "microphone_capture_failed", "recognition_failed",
        "board_mic_busy", "board_mic_offline", "board_mic_unauthorized",
    ] | None = None


class ConfigDifference(Payload):
    key: str
    standard: int | float
    demo: int | float


class Health(EventCursor):
    now_ms: int
    mode: str
    interaction_mode: InteractionMode
    interaction_mode_last_change: InteractionModeLastChange | None = None
    model_backend: str
    model: str | None
    model_fallback_reason: str | None
    config_version: str
    config_profile: ConfigProfile = "standard"
    config_differences: list[ConfigDifference] = Field(default_factory=list)
    profile_version: str | None
    sources: dict[str, SourceHealth]
    slots: dict[str, SlotHealth]
    tick_error: str | None
    decision_backend: Literal["rules", "xgboost"]
    decision_model_version: str | None
    decision_fallback_reason: str | None
    base_retrain_suggested: bool = False
    base_retrain_reasons: list[Literal["replay_loss_not_improved", "adapter_at_constraint"]] = Field(default_factory=list)
    signal_seconds: float
    valid_seconds: float
    latest_event_seq: int
    voice: VoiceHealth
    perception_status: PerceptionState = "disabled"
    perception_reason: str | None = None
    devices: dict[str, Literal["online", "offline", "unconfigured", "never_seen"]] = Field(default_factory=dict)


class ChatInput(Payload):
    message: str = Field(min_length=1)


class TurnID(Payload):
    turn_id: int


class MemoryText(Payload):
    text: str


class ProfileProposal(Payload):
    action: Literal["add", "update", "retire"]
    entry_id: str | None = None
    text: str | None = None
    text_en: str | None = None
    category: Literal["habit", "preference", "fact"] | None = None
    evidence: list[str] = Field(min_length=1)
    sample_count: int = Field(ge=0)


ProfileAction = Literal["created", "updated", "unchanged", "retired"]


class ProposalResult(Payload):
    proposal_id: str
    entry_id: str | None = None
    status: Literal["accepted", "rejected"]
    reason: str | None = None
    action: ProfileAction | None = None


class ProfileEntry(Payload):
    entry_id: str
    text: str
    text_en: str | None = None
    category: Literal["habit", "preference", "fact"]
    evidence: list[str]
    sample_count: int
    source: Literal["consolidation", "chat", "user"]
    status: Literal["active", "watching", "retired"]
    created_ms: int
    updated_ms: int


class ProfileVersion(Payload):
    version: str
    session_id: str | None
    cutoff_ms: int
    entries: list[ProfileEntry]
    habitual_ms: float | None = None
    acceptance_counts: dict[str, list[int]] = Field(default_factory=dict)
    history_context_fields: list[str] = Field(default_factory=list)


class ProfileVersionSummary(Payload):
    version: str
    session_id: str | None
    cutoff_ms: int
    frozen: bool


class ModelProposal(Payload):
    action: Literal["add", "update", "retire"]
    entry_id: str | None = Field(description="新增填 null，修改或淘汰填已有条目编号。")
    text: str | None = Field(description="新增或修改填写正文，淘汰填 null。")
    text_en: str | None = Field(description="新增或修改时填写同一正文的英文，淘汰填 null。")
    category: Literal["habit", "preference", "fact"] | None
    evidence: list[str] = Field(description="只填写输入中已列出的记录编号。")
    sample_count: int = Field(description="统计中的实际样本数。")

    @model_validator(mode="after")
    def require_english_text(self) -> ModelProposal:
        if self.action != "retire" and (not self.text_en or not self.text_en.strip()):
            raise ValueError("English text is required for new or updated model proposals")
        return self


class ConsolidationOutput(Payload):
    summary: str
    summary_en: str
    proposals: list[ModelProposal]


class ConsolidationRecord(Payload):
    session_id: str
    created_ms: int
    effective_ms: int
    statistics: ConsolidationStatistics
    summary: str
    summary_en: str | None = None
    method: Literal["model", "template", "skipped"]
    error: str | None
    model_elapsed_ms: int | None
    contains_simulated_data: bool
    contains_replay_data: bool = False
    config_profile: ConfigProfile = "standard"


class SessionTime(Payload):
    effective_ms: int
    break_count: int
    break_ms: int
    state_proportions: dict[str, float]
    state_changes: int
    state_denominator_ms: int | None = None


class SessionEnvironment(Payload):
    co2_mean_ppm: float | None
    co2_peak_ppm: float | None
    co2_change_ppm: float | None
    temperature_range_c: tuple[float, float] | None
    humidity_range_pct: tuple[float, float] | None
    missing_ms: int


class ConsolidationStatistics(Payload):
    time: SessionTime
    environment: SessionEnvironment


class SessionQuality(Payload):
    online_proportions: dict[str, float]
    invalid_counts: dict[str, int]
    unmapped_counts: dict[str, int]
    online_denominator_ms: int | None = None


class SessionProbe(Payload):
    probe_id: str
    prompted_ms: int
    answered_ms: int | None
    status: str
    activity: str | None
    energy: str | None
    suitability: str | None


class SessionRecord(Payload):
    session_id: str
    started_ms: int
    ended_ms: int
    timezone: str
    goal_minutes: float | None
    goal_source: Literal["default", "explicit"] | None = None
    note: str | None
    mode: Literal["baseline", "live"]
    data_origin: Literal["real", "simulated", "mixed"]
    contains_simulated_data: bool
    contains_replay_data: bool = False
    time: SessionTime
    environment: SessionEnvironment
    decisions: list[DecisionRecord]
    probes: list[SessionProbe]
    summary: ConsolidationRecord | None
    profile_proposals: list[ProposalResult]
    config_version: str
    config_profile: ConfigProfile = "standard"
    profile_version: str
    quality: SessionQuality
    exploration_count: int = 0


class ProfileRebuild(Payload):
    entries: int
    skipped_proposals: int
