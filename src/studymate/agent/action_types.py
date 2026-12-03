"""Shared Agent configuration and dashboard models for main-board actions."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

ActionName = Literal["selfcheck", "short_rest", "ventilate", "wrapup"]
ActionKind = Literal["display", "gesture", "sound", "audio"]
ActionResult = Literal["accepted", "done", "busy", "expired", "error"]
Target = Literal["oled", "servo", "speaker"]
PanelKind = Literal["display", "gesture", "sound", "voice"]
PanelResult = Literal["ok", "failed", "timeout", "skipped"]
TARGETS = {"display": "oled", "gesture": "servo", "sound": "speaker", "voice": "speaker"}
ACTION_TIMEOUT_MS = {"display": 20_000, "gesture": 20_000, "sound": 20_000, "voice": 30_000}
Line = Annotated[str, StringConstraints(max_length=16, pattern=r"^[ -~]*$")]
RequestId = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]


class ActionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class DisplayParams(ActionPayload):
    lines: list[Line] = Field(max_length=2)
    hold_s: float = Field(default=20.0, ge=1, le=60)


class GestureParams(ActionPayload):
    name: Literal["raise_hand"] = "raise_hand"
    hold_s: float = Field(default=3.0, ge=0, le=10)


class SoundParams(ActionPayload):
    name: Literal["chime"] = "chime"
    volume: float = Field(default=0.2, ge=0, le=1)


class ActionGroup(ActionPayload):
    display: DisplayParams | None = None
    gesture: GestureParams | None = None
    sound: SoundParams | None = None
    voice: str | None = Field(default=None, min_length=1)


def default_action_map() -> dict[ActionName, ActionGroup]:
    content = {
        "selfcheck": (["Quick check:", "still on task?"], "Quick check. Are you still on task?"),
        "short_rest": (["Short break?", "2-5 min"], "Would you like a short break?"),
        "ventilate": (["CO2 is high", "open a window?"], "Carbon dioxide is high. Please open a window."),
        "wrapup": (["Goal reached", "wrap up?"], "You reached your goal. Ready to wrap up?"),
    }
    return {
        name: ActionGroup(
            display=DisplayParams(lines=lines),
            gesture=GestureParams() if name != "ventilate" else None,
            sound=SoundParams(),
            voice=phrase,
        )
        for name, (lines, phrase) in content.items()
    }


class ActionTest(ActionPayload):
    target: Literal["oled", "servo", "speaker", "all"] | None = None
    action: ActionName | None = None
    request_id: RequestId | None = None

    @model_validator(mode="after")
    def valid_target(self):
        if self.target is None and self.action is None:
            raise ValueError("provide target or action")
        if self.action is not None and self.target not in (None, "all"):
            raise ValueError("action requires target all")
        return self


class BoardReceipt(ActionPayload):
    model_config = ConfigDict(extra="ignore")

    id: str
    kind: ActionKind | None
    result: ActionResult
    reason: str | None = None
    completed_ms: int | None = Field(default=None, ge=0)
    written_bytes: int | None = Field(default=None, ge=0)


class BoardActuator(ActionPayload):
    model_config = ConfigDict(extra="ignore")

    initialized: bool
    initialization_error: str | None = None
    busy: bool
    last_action: BoardReceipt | None = None
    pwm_active: bool | None = None


class ActuatorSummary(ActionPayload):
    last_kind: PanelKind | None
    last_result: PanelResult | None
    last_ts_ms: int | None


class ActionRecord(ActionPayload):
    action_id: str
    ts_ms: int
    target: Target
    kind: PanelKind
    trigger: Literal["decision", "manual"]
    decision_id: str | None
    group_id: str
    request_id: RequestId | None = None
    result: PanelResult | None
    error: str | None
    duration_ms: int | None
    detail: str
    timeout_ms: int


class ActionTestResult(ActionPayload):
    group_id: str
    actions: list[ActionRecord]
    min_interval_ms: int


class ActionPage(ActionPayload):
    actions: list[ActionRecord]
    next_cursor: str | None
    as_of_seq: int


ACTION_FIELDS = (
    "action_id,ts_ms,target,kind,CASE WHEN decision_id IS NULL THEN 'manual' ELSE 'decision' END AS trigger,"
    "decision_id,group_id,request_id,result,error,MAX(completed_ms-ts_ms,0) AS duration_ms,detail,"
    f"CASE WHEN kind='voice' THEN {ACTION_TIMEOUT_MS['voice']} ELSE {ACTION_TIMEOUT_MS['display']} END AS timeout_ms"
)
ACTION_JSON = (
    "json_object('action_id',action_id,'ts_ms',ts_ms,'target',target,'kind',kind,'trigger',trigger,"
    "'decision_id',decision_id,'group_id',group_id,'request_id',request_id,"
    "'result',result,'error',error,'duration_ms',duration_ms,"
    "'detail',detail,'timeout_ms',timeout_ms)"
)
