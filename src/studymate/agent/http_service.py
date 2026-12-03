import asyncio
from contextlib import asynccontextmanager
from datetime import date
import json
from pathlib import Path
from typing import Annotated, Literal

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field, FiniteFloat

from .action_types import ActionPage, ActionTest, ActionTestResult, PanelKind, Target
from .actions import ActionUnavailable
from .adapter_store import AdapterUnavailable, UnknownAdapter
from .camera_relay import CameraPreviewStatus, CameraRelay, CameraStreamResponse, LOCAL_CAMERA_PATH, local_camera_url
from .chat import DialogueUnavailable, TERMINAL_EVENTS
from .clock import unix_ms
from .devices import CAMERA_SOURCE_ID, DeviceView, configured_camera_url, endpoint
from .events import ENV, MAX_TS_MS
from .model import select_model
from .preview_status import PreviewMonitor, PreviewStatus
from .probe_options import ACTIVITIES, ENERGIES, QUESTIONS, SUITABILITIES
from .service import StudyService
from .service_store import ServiceStore
from .video_control import Enrollment, EnrollmentRequest, SourceList, SourceSelection, SourceSwitch, VideoControl, VideoSource
from .service_types import (
    EVENT_PAGE_LIMIT, ActiveVoiceTurn, AdapterComparison, AdapterRollback, AdapterRollbackInput, AdapterVersions,
    BatchResult, ChatInput, DecisionRecord, EventOrder, ExplorationAnswer, FeedbackInput, Health,
    IngestBatch, IngestEvent, IngestResult, InputEventPage, InteractionModeChange, InteractionModeResult, MemoryText,
    Payload, PerceptionStatus, PerceptionStatusSnapshot, ProbeInput, ProbeOptions,
    ProbeQuestion, ProfileEntry, ProfileRebuild, ProfileVersion, ProfileVersionSummary, ProposalResult,
    RecordID, ServiceSettings, SessionRecord, SessionResult, Snapshot, StartInput, StreamEvent, TurnID,
    VoiceConversationDetail, VoiceConversationPage, VoiceConversationRecord, VoiceConversationStatus,
    VoiceEffectInput, VoiceEffectStatus, VoiceOptions, VoicePreviewResult, VoiceSelectionRequest, VoiceSelectionResult,
    VoiceSelftestInput, VoiceSelftestResult, VoiceTurnId, WakeInput, WakeStatus,
)

DASHBOARD_ROOT = Path(__file__).resolve().parents[3] / "web" / "dist"
PageLimit = Annotated[int, Query(ge=1, le=EVENT_PAGE_LIMIT)]
Timestamp = Annotated[int | None, Query(ge=0, le=MAX_TS_MS)]
BeforeSequence = Annotated[int | None, Query(ge=1, le=2**63 - 1)]
ActionCursor = Annotated[str | None, Query(pattern=r"^[0-9]{1,19}\.[1-9][0-9]{0,18}(\.group)?$")]
StreamSequence = Annotated[int, Field(ge=0, le=2**63 - 1)]
StreamEpoch = Annotated[str | None, Query(min_length=1, max_length=64)]


class ServerError(Payload):
    detail: str


class ManualAction(Payload):
    target: Target
    kind: PanelKind


class DashboardConfig(Payload):
    video_preview_url: str | None
    manual_group: list[ManualAction]
    manual_actions_configured: bool


class AccelerationSample(Payload):
    status: Literal["valid", "warming_up", "unavailable"]
    axes_g: tuple[FiniteFloat, FiniteFloat, FiniteFloat] | None = None
    device_ms: int | None = Field(default=None, ge=0)
    data_origin: Literal["real"] = "real"


class BoardAccelerationSample(AccelerationSample):
    age_ms: int | None = Field(default=None, ge=0)


class AccelerationReading(AccelerationSample):
    ts_ms: int | None = None


async def subscribe(service: StudyService, after: int, turn_id: int | None = None):
    store = service.store
    interval = service.settings.stream_heartbeat_seconds
    clock = asyncio.get_running_loop().time
    heartbeat = clock() + interval if interval is not None else None
    with store.live_stream(turn_id is None) as transcripts:
        while True:
            events = store.events_after(after, turn_id, limit=256)
            for event in events:
                after = event.seq
                if (transcript := transcripts.pop(after, None)) is not None:
                    event.data["transcript"] = transcript
                yield f"id: {event.seq}\nevent: {event.kind}\ndata: {event.model_dump_json()}\n\n"
                if interval is not None:
                    heartbeat = clock() + interval
                if turn_id is not None and event.kind in TERMINAL_EVENTS:
                    return
            if events:
                continue
            if store.streams_closing:
                return
            if turn_id is not None:
                status = store.db.execute("SELECT status FROM chat_turns WHERE turn_id=?", (turn_id,)).fetchone()
                if status is None or status[0] != "running":
                    return
            store.changed.clear()
            try:
                async with asyncio.timeout_at(heartbeat):
                    await store.changed.wait()
            except TimeoutError:
                yield ": heartbeat\n\n"
                heartbeat = clock() + interval


def create_app(
    db=None, *, config=None, settings=None, mode="baseline", force_fake=False, model=None,
    clock=unix_ms, simulator=None, perception_command=None, defer_perception_start=False,
) -> FastAPI:
    settings = settings or ServiceSettings()
    preview = PreviewMonitor(
        settings.video_preview_url, stall_seconds=settings.video_preview_stall_seconds, clock=clock,
    )
    video = VideoControl(settings.perception_control_port, switch_timeout=settings.video_source_switch_timeout_seconds)
    camera_url = configured_camera_url(settings)
    unconfigured_camera = CameraRelay(None, clock=clock) if not camera_url else None

    @asynccontextmanager
    async def lifespan(app):
        resolved = model if model is not None else await select_model(settings, force_fake=force_fake)
        with ServiceStore(db, clock=clock) as store:
            service = StudyService(
                store, settings, resolved, config=config, mode=mode, simulator=simulator,
                perception_command=perception_command,
            )
            app.state.service = service
            service.start()
            if not defer_perception_start:
                service.perception.start()
            try:
                yield
            finally:
                await service.close()

    app = FastAPI(title="StudyMate", lifespan=lifespan, docs_url=None, redoc_url=None)

    def service() -> StudyService:
        return app.state.service

    def check_stream_epoch(current, epoch):
        if epoch is not None and epoch != current.store.epoch:
            raise HTTPException(409, {
                "code": "epoch_mismatch", "epoch": current.store.epoch, "seq": current.store.latest_event_seq(),
            })

    @app.exception_handler(ValueError)
    async def invalid(request: Request, error: ValueError):
        return JSONResponse(status_code=409, content=ServerError(detail=str(error)).model_dump())

    @app.exception_handler(DialogueUnavailable)
    async def dialogue_unavailable(request: Request, error: DialogueUnavailable):
        return JSONResponse(status_code=409, content={"detail": {"code": str(error)}})

    @app.post("/events", response_model=IngestResult)
    async def add_event(payload: IngestEvent):
        return service().ingest([payload.root])[0]

    @app.post("/events/batch", response_model=BatchResult)
    async def add_batch(payload: IngestBatch):
        return BatchResult(results=service().ingest([item.root for item in payload.events]))

    def event_page(**options) -> InputEventPage:
        since, until = options["since"], options["until"]
        if since is not None and until is not None and since > until:
            raise HTTPException(422, "since must be no later than until")
        return service().store.input_events(**options)

    @app.get("/events", response_model=InputEventPage)
    async def input_events(
        source: str | None = None, type: str | None = None, before: Timestamp = None,
        before_seq: BeforeSequence = None, since: Timestamp = None, until: Timestamp = None,
        order: EventOrder | None = None, limit: PageLimit = 200,
    ):
        ordering = order or ("time" if any(bound is not None for bound in (before, since, until)) else "seq")
        return event_page(
            source=source, kind=type, before=before, before_seq=before_seq,
            since=since, until=until, order=ordering, limit=limit,
        )

    @app.get("/events/environment", response_model=InputEventPage)
    async def environment_events(
        since: Timestamp = None, until: Timestamp = None, source: str | None = None,
        before: Timestamp = None, before_seq: BeforeSequence = None, limit: PageLimit = 200,
    ):
        return event_page(
            source=source, kind=ENV, since=since, until=until, before=before, before_seq=before_seq,
            order="time", limit=limit, skip_device_outages=True,
        )

    @app.get("/events/stream", response_class=StreamingResponse)
    async def stream(
        after: Annotated[StreamSequence | Literal["latest"], Query()] = 0,
        last_event_id: Annotated[int | None, Header(alias="Last-Event-ID", ge=0, le=2**63 - 1)] = None,
        epoch: StreamEpoch = None,
    ):
        current = service()
        check_stream_epoch(current, epoch)
        if after == "latest":
            cursor = current.store.latest_event_seq() if last_event_id is None else last_event_id
        else:
            cursor = max(after, last_event_id or 0)
        return StreamingResponse(
            subscribe(current, cursor), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-StudyMate-Epoch": current.store.epoch},
        )

    @app.post("/sessions/start", response_model=SessionResult)
    async def begin(payload: StartInput | None = None):
        return service().session("start", payload)

    @app.post("/sessions/{action}", response_model=SessionResult)
    async def session_action(action: str):
        if action not in {"pause", "resume", "break", "break_start", "break_end", "stop"}:
            raise HTTPException(404, "unknown session action")
        return service().session(action)

    @app.delete("/sessions/{session_id}", response_model=RecordID)
    async def remove_session(session_id: str):
        service().remove_session(session_id)
        return RecordID(record_id=session_id)

    @app.post("/feedback", response_model=RecordID)
    async def feedback(payload: FeedbackInput):
        record = service().feedback(**payload.model_dump())
        return RecordID(record_id=record)

    @app.get("/probes/options", response_model=ProbeOptions)
    async def probe_options():
        keys = ("activity", "energy", "suitability")
        return ProbeOptions(
            activity=list(ACTIVITIES), energy=list(ENERGIES), suitability=list(SUITABILITIES),
            questions=[ProbeQuestion(key=key, title=title) for key, (title, _) in zip(keys, QUESTIONS, strict=True)],
            option_labels=ACTIVITIES | ENERGIES | SUITABILITIES,
        )

    @app.post("/probes/{probe_id}/answer", response_model=RecordID)
    async def answer(probe_id: str, payload: ProbeInput):
        service().answer_probe(probe_id, **payload.model_dump())
        return RecordID(record_id=probe_id)

    @app.get("/state", response_model=Snapshot)
    async def state():
        return service().snapshot()

    @app.get("/decisions", response_model=list[DecisionRecord])
    async def decisions(session_id: str | None = None):
        return service().decisions(session_id)

    @app.get("/decisions/{decision_id}", response_model=DecisionRecord)
    async def decision_detail(decision_id: str):
        item = service().decision(decision_id, with_contributions=True)
        if item is None:
            raise HTTPException(404, "unknown decision")
        return item

    @app.post("/decisions/{decision_id}/exploration-answer", response_model=DecisionRecord)
    async def answer_exploration(decision_id: str, payload: ExplorationAnswer):
        current = service()
        if current.decision(decision_id) is None:
            raise HTTPException(404, "unknown decision")
        return current.answer_exploration(decision_id, payload.answer)

    @app.get("/decision-model/versions", response_model=AdapterVersions)
    async def adapter_versions():
        return service().adapters.versions()

    @app.post("/decision-model/rollback", response_model=AdapterRollback)
    async def adapter_rollback(payload: AdapterRollbackInput):
        try:
            return service().adapters.rollback(payload.version, source=payload.source)
        except UnknownAdapter as error:
            raise HTTPException(404, "unknown adapter version") from error
        except AdapterUnavailable as error:
            raise HTTPException(409, str(error)) from error

    @app.get("/decisions/{decision_id}/compare", response_model=AdapterComparison)
    async def compare_decision(decision_id: str, left: str, right: str):
        current = service()
        decision = current.decision(decision_id)
        if decision is None:
            raise HTTPException(404, "unknown decision")
        try:
            return current.adapters.compare(decision, left, right)
        except UnknownAdapter as error:
            raise HTTPException(404, "unknown adapter version") from error
        except AdapterUnavailable as error:
            raise HTTPException(409, str(error)) from error

    @app.get("/health", response_model=Health)
    async def health():
        return service().health()

    @app.post("/interaction-mode", response_model=InteractionModeResult)
    async def set_interaction_mode(payload: InteractionModeChange):
        return service().set_interaction_mode(payload.interaction_mode, source=payload.source)

    @app.get("/voice/voices", response_model=VoiceOptions)
    async def voice_list():
        return await service().voice_profiles.list()

    @app.post("/voice/voice", response_model=VoiceSelectionResult)
    async def voice_select(selection: VoiceSelectionRequest):
        return await service().voice_profiles.switch(selection)

    @app.get("/voice/effect", response_model=VoiceEffectStatus)
    async def voice_effect():
        return service().effect_status()

    @app.post("/voice/effect", response_model=VoiceEffectStatus)
    async def voice_set_effect(payload: VoiceEffectInput):
        return service().set_voice_effect(payload.preset)

    @app.post("/voice/preview", response_model=VoicePreviewResult)
    async def voice_preview(selection: VoiceSelectionRequest):
        return await service().voice_profiles.preview(selection)

    @app.post("/voice/selftest", response_model=VoiceSelftestResult)
    async def voice_selftest(payload: VoiceSelftestInput):
        return await service().voice.selftest(payload.volume)

    @app.get("/voice/turn", response_model=ActiveVoiceTurn | None)
    async def voice_turn():
        return service().voice_dialogue.current

    @app.post("/voice/wake", response_model=WakeStatus)
    async def voice_wake(payload: WakeInput):
        return service().wake.set_enabled(payload.enabled)

    @app.post("/voice/turn/start", response_model=VoiceTurnId)
    async def voice_turn_start():
        return service().voice_dialogue.start()

    @app.post("/voice/turn/stop", response_model=VoiceTurnId)
    async def voice_turn_stop(payload: VoiceTurnId | None = None):
        return service().voice_dialogue.stop(payload.voice_turn_id if payload else None)

    @app.post("/voice/conversation/start", response_model=VoiceConversationStatus)
    async def voice_conversation_start():
        return await service().voice_conversation.start()

    @app.post("/voice/conversation/stop", response_model=VoiceConversationRecord)
    async def voice_conversation_stop():
        return await service().voice_conversation.stop()

    @app.get("/voice/conversations", response_model=VoiceConversationPage)
    async def voice_conversations(limit: PageLimit = 200):
        store = service().store
        return {"as_of_seq": store.latest_event_seq(), "conversations": [dict(row) for row in store.voice_conversations(limit)]}

    @app.get("/voice/conversations/{conversation_id}", response_model=VoiceConversationDetail)
    async def voice_conversation_detail(conversation_id: str):
        store = service().store
        row = store.voice_conversation(conversation_id)
        if row is None:
            raise HTTPException(404, "unknown conversation")
        return {**dict(row), "as_of_seq": store.latest_event_seq(),
                "turns": [dict(turn) | {"timings": json.loads(turn["timings"]) if turn["timings"] else None}
                          for turn in store.voice_conversation_turns(conversation_id)]}

    @app.post("/chat", response_class=StreamingResponse)
    async def chat(payload: ChatInput):
        current = service()
        turn = current.chat.start(payload.message)
        return StreamingResponse(
            subscribe(current, 0, turn), media_type="text/event-stream",
            headers={"X-StudyMate-Turn-ID": str(turn), "Cache-Control": "no-cache", "X-StudyMate-Epoch": current.store.epoch},
        )

    @app.post("/chat/turns/{turn_id}/cancel", response_model=TurnID)
    async def cancel(turn_id: int):
        if not service().chat.cancel(turn_id):
            raise HTTPException(409, "turn is not running")
        return TurnID(turn_id=turn_id)

    @app.get("/chat/history", response_model=list[StreamEvent])
    async def history(after: Annotated[int, Query(ge=0)] = 0, turn_id: int | None = None):
        return service().store.events_after(after, turn_id, chat_only=True)

    @app.get("/chat/turns/{turn_id}/events", response_class=StreamingResponse)
    async def turn_events(
        turn_id: int, after: Annotated[int, Query(ge=0)] = 0,
        last_event_id: Annotated[int | None, Header(alias="Last-Event-ID", ge=0)] = None,
        epoch: StreamEpoch = None,
    ):
        current = service()
        check_stream_epoch(current, epoch)
        if not current.db.execute("SELECT 1 FROM chat_turns WHERE turn_id=?", (turn_id,)).fetchone():
            raise HTTPException(404, "turn does not exist")
        return StreamingResponse(
            subscribe(current, max(after, last_event_id or 0), turn_id), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-StudyMate-Epoch": current.store.epoch},
        )

    @app.get("/profile", response_model=list[ProfileEntry])
    async def profile():
        return service().profile.entries()

    @app.get("/profile/versions", response_model=list[ProfileVersionSummary])
    async def profile_versions():
        return service().profile.versions()

    @app.get("/profile/versions/{version}", response_model=ProfileVersion)
    async def profile_version(version: str):
        snapshot = service().profile.version(version=version)
        if snapshot is None:
            raise HTTPException(404, "profile version does not exist")
        return snapshot

    @app.post("/profile/proposals", response_model=ProposalResult)
    async def propose(payload: IngestEvent):
        current = service()
        return current.profile.propose(payload.root, "user", session_id=current.session_id)

    @app.patch("/profile/{entry_id}", response_model=ProposalResult)
    async def edit_profile(entry_id: str, payload: MemoryText):
        current = service()
        return current.profile.user_edit(entry_id, payload.text, session_id=current.session_id)

    @app.delete("/profile/{entry_id}", response_model=ProposalResult)
    async def delete_profile(entry_id: str):
        current = service()
        return current.profile.user_edit(entry_id, None, session_id=current.session_id)

    @app.post("/profile/rebuild", response_model=ProfileRebuild)
    async def rebuild():
        return service().profile.rebuild()

    @app.get("/records", response_model=list[SessionRecord])
    async def list_records(day: date):
        return service().records(day)

    @app.get("/records/{session_id}", response_model=SessionRecord)
    async def get_record(session_id: str):
        record = service().record(session_id)
        if record is None:
            raise HTTPException(404, "session record is not available")
        return record

    @app.post("/records/{session_id}/recompute", response_model=SessionRecord)
    async def recalculate(session_id: str):
        return service().recalculate(session_id)

    @app.get("/dashboard/config", response_model=DashboardConfig)
    async def dashboard_config():
        current = service()
        return DashboardConfig(
            video_preview_url=current.settings.video_preview_url,
            manual_actions_configured=bool(current.settings.main_action_token),
            manual_group=[
                ManualAction(target=plan.target, kind=plan.kind)
                for plan in current.actions.plans("short_rest", default=True)
            ],
        )

    @app.get("/dashboard/preview-status", response_model=PreviewStatus)
    async def dashboard_preview_status(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await preview.read()

    @app.get("/dashboard/camera-preview")
    async def dashboard_camera_preview(_: Annotated[Literal["1"], Header(alias="X-StudyMate-Preview")]):
        return camera_stream()

    @app.get("/dashboard/camera-preview/status", response_model=CameraPreviewStatus)
    async def dashboard_camera_preview_status(response: Response):
        response.headers["Cache-Control"] = "no-store"
        relay = unconfigured_camera or service().camera_relay
        return relay.status()

    @app.get(LOCAL_CAMERA_PATH)
    async def perception_camera_preview(request: Request):
        if (request.client is None or request.client.host != "127.0.0.1" or request.url.hostname != "127.0.0.1"
                or "sec-fetch-site" in request.headers or "origin" in request.headers):
            raise HTTPException(403)
        return camera_stream()

    def camera_stream():
        if not camera_url:
            raise HTTPException(503, "camera_unconfigured")
        return CameraStreamResponse(service().camera_relay)

    @app.get("/dashboard/video-sources", response_model=SourceList)
    async def dashboard_video_sources(response: Response):
        response.headers["Cache-Control"] = "no-store"
        listing = await video.sources()
        if camera_url and not any(item.id == CAMERA_SOURCE_ID for item in listing.sources):
            listing.sources.append(
                VideoSource(id=CAMERA_SOURCE_ID, kind="http", value=local_camera_url(settings.port), label="摄像头板"),
            )
        return listing

    @app.get("/dashboard/devices", response_model=DeviceView)
    async def dashboard_devices(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return service().devices.view()

    @app.get("/dashboard/accelerometer", response_model=AccelerationReading)
    async def dashboard_accelerometer(response: Response):
        board_url = service().devices.main.url
        response.headers["Cache-Control"] = "no-store"
        if not board_url:
            raise HTTPException(503, "board_unconfigured")
        try:
            async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
                reading = await client.get(endpoint(board_url, "motion"))
                received_ms = clock()
            if reading.status_code == 404:
                raise HTTPException(503, "motion_unsupported")
            reading.raise_for_status()
            sample = BoardAccelerationSample.model_validate_json(reading.content)
            if (sample.status == "valid") != (sample.axes_g is not None):
                raise ValueError("motion_status_mismatch")
            if ((sample.device_ms is None) != (sample.age_ms is None)
                    or (sample.status != "valid" and sample.device_ms is not None)):
                raise ValueError("motion_timestamp_mismatch")
            return AccelerationReading(
                status=sample.status, axes_g=sample.axes_g, device_ms=sample.device_ms,
                ts_ms=max(0, received_ms - sample.age_ms) if sample.age_ms is not None else None,
            )
        except (httpx.HTTPError, ValueError) as error:
            raise HTTPException(503, "motion_unavailable") from error

    @app.get("/dashboard/actions", response_model=ActionPage)
    async def dashboard_actions(decision_id: str | None = None, cursor: ActionCursor = None, limit: PageLimit = 200):
        boundary = None
        if cursor is not None:
            ts_ms, seq, *entry = cursor.split(".")
            boundary = (int(ts_ms), int(bool(entry)), int(seq))
            if max(boundary) > 2**63 - 1:
                raise HTTPException(422, "invalid action cursor")
        return service().actions.view(limit, boundary, decision_id)

    @app.post("/dashboard/actions/test", response_model=ActionTestResult)
    async def dashboard_action_test(payload: ActionTest):
        try:
            return await service().actions.test(payload)
        except ActionUnavailable as error:
            detail = {"code": error.error}
            if error.retry_after_ms is not None:
                detail["retry_after_ms"] = error.retry_after_ms
            status = 429 if error.error == "rate_limited" else 409
            raise HTTPException(status, detail) from error

    @app.post("/dashboard/video-source", response_model=SourceSwitch)
    async def dashboard_video_source(payload: SourceSelection):
        return await video.switch(payload)

    @app.get("/dashboard/perception-status", response_model=PerceptionStatusSnapshot)
    async def dashboard_perception_status(response: Response):
        response.headers["Cache-Control"] = "no-store"
        current = service()
        return PerceptionStatusSnapshot(
            **current.perception_status().model_dump(), server_now_ms=current.store.clock(), epoch=current.store.epoch,
        )

    @app.post("/dashboard/perception/restart", response_model=PerceptionStatus)
    async def dashboard_perception_restart():
        return await service().perception.restart()

    @app.post("/dashboard/perception/enroll", response_model=EnrollmentRequest)
    async def dashboard_perception_enroll():
        return await service().perception.enroll()

    @app.delete("/dashboard/perception/enroll", response_model=Enrollment)
    async def dashboard_perception_clear_enrollment():
        return await service().perception.clear_enrollment()

    if DASHBOARD_ROOT.is_dir():
        app.mount("/", StaticFiles(directory=DASHBOARD_ROOT, html=True), name="dashboard")

    return app
