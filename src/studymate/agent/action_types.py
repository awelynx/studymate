"""Shared Agent configuration and dashboard models for main-board actions."""

import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

ActionName = Literal["selfcheck", "short_rest", "ventilate", "wrapup"]
ReminderName = ActionName | Literal["exploration"]
ActionKind = Literal["display", "gesture", "sound", "audio"]
ActionResult = Literal["accepted", "done", "busy", "expired", "error"]
Target = Literal["oled", "servo", "speaker"]
PanelKind = Literal["display", "gesture", "sound", "voice"]
PanelResult = Literal["ok", "failed", "timeout", "skipped"]
Expression = Literal["blink", "happy", "tired", "listening", "focus", "buddy"]
InteractionMode = Literal["focus", "buddy"]
InteractionModeSource = Literal["tap", "voice", "panel"]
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
    expression: Expression | None = None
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
            expression={"selfcheck": "blink", "short_rest": "tired", "ventilate": "blink", "wrapup": "happy"}[name],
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
    display: DisplayParams | None = None
    gesture: GestureParams | None = None
    sound: SoundParams | None = None
    expression: Expression | None = None

    @model_validator(mode="after")
    def valid_target(self):
        if self.target is None and self.action is None:
            raise ValueError("provide target or action")
        if self.action is not None and self.target not in (None, "all"):
            raise ValueError("action requires target all")
        for kind in ("display", "gesture", "sound"):
            if getattr(self, kind) is not None and self.target != TARGETS[kind]:
                raise ValueError(f"{kind} parameters require target {TARGETS[kind]}")
        if self.expression is not None and (self.target != "oled" or self.display is not None):
            raise ValueError("expression requires target oled without display parameters")
        return self

    def custom_group(self) -> ActionGroup | None:
        if self.display is None and self.gesture is None and self.sound is None:
            return None
        return ActionGroup(display=self.display, gesture=self.gesture, sound=self.sound)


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


class SuppressedOutput(ActionPayload):
    kind: PanelKind
    reason: str


class OutputAudit(ActionPayload):
    planned_outputs: list[PanelKind] = Field(default_factory=list)
    delivered_outputs: list[PanelKind] = Field(default_factory=list)
    suppressed_outputs: list[SuppressedOutput] = Field(default_factory=list)


class ActionRecord(OutputAudit):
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


class SuppressedActionGroup(OutputAudit):
    group_id: str
    status: Literal["suppressed"]
    published_ms: int
    reason: str
    decision_id: str | None
    request_id: RequestId | None = None


class ActionTestResult(ActionPayload):
    group_id: str
    actions: list[ActionRecord]
    min_interval_ms: int
    replayed: bool = False


class ActionPage(ActionPayload):
    actions: list[ActionRecord | SuppressedActionGroup]
    next_cursor: str | None
    as_of_seq: int


OUTPUT_FIELDS = ("planned_outputs", "delivered_outputs", "suppressed_outputs")


def output_columns(where):
    channels = "SELECT kind FROM hardware_action_outputs WHERE " + where
    ordered = " GROUP BY kind ORDER BY MIN(position),kind"
    suppressed = (
        f"SELECT kind,reason FROM hardware_action_outputs WHERE {where} AND status='suppressed' "
        "GROUP BY kind,reason ORDER BY MIN(position),kind,reason"
    )
    return (
        f"(SELECT json_group_array(kind) FROM ({channels}{ordered})) AS planned_outputs,"
        f"(SELECT json_group_array(kind) FROM ({channels} AND status='delivered'{ordered})) AS delivered_outputs,"
        f"(SELECT json_group_array(json_object('kind',kind,'reason',reason)) FROM ({suppressed})) AS suppressed_outputs"
    )


def decode_outputs(record):
    for field in OUTPUT_FIELDS:
        record[field] = json.loads(record[field])
    return record


ACTION_FIELDS = (
    "action_id,ts_ms,target,kind,CASE WHEN decision_id IS NULL THEN 'manual' ELSE 'decision' END AS trigger,"
    "decision_id,group_id,request_id,result,error,MAX(completed_ms-ts_ms,0) AS duration_ms,detail,"
    f"CASE WHEN kind='voice' THEN {ACTION_TIMEOUT_MS['voice']} ELSE {ACTION_TIMEOUT_MS['display']} END AS timeout_ms,"
    f"{output_columns('group_id=hardware_actions.group_id')}"
)
ACTION_JSON = (
    "json_object('action_id',action_id,'ts_ms',ts_ms,'target',target,'kind',kind,'trigger',trigger,"
    "'decision_id',decision_id,'group_id',group_id,'request_id',request_id,"
    "'result',result,'error',error,'duration_ms',duration_ms,"
    "'detail',detail,'timeout_ms',timeout_ms,"
    f"{','.join(f'{field!r},json({field})' for field in OUTPUT_FIELDS)})"
)
SUPPRESSED_GROUP_FIELDS = (
    "group_id,status,published_ms,reason,decision_id,request_id,"
    f"{output_columns('group_id=hardware_action_groups.group_id')}"
)
SUPPRESSED_GROUP_JSON = (
    "json_object('group_id',group_id,'status',status,'published_ms',published_ms,"
    "'reason',reason,'decision_id',decision_id,'request_id',request_id,"
    f"{','.join(f'{field!r},json({field})' for field in OUTPUT_FIELDS)})"
)
