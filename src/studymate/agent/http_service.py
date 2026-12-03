import asyncio
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field

from .action_types import ActionPage, ActionTest, ActionTestResult, PanelKind, Target
from .actions import ActionUnavailable
from .chat import DialogueUnavailable, TERMINAL_EVENTS
from .clock import unix_ms
from .devices import CAMERA_SOURCE_ID, DeviceView, configured_camera_url, endpoint
from .events import ENV, MAX_TS_MS
from .model import select_model
from .preview_status import PreviewMonitor, PreviewStatus
from .probe_options import ACTIVITIES, ENERGIES, QUESTIONS, SUITABILITIES
from .service import StudyService
from .service_store import ServiceStore
from .video_control import Enrollment, SourceList, SourceSelection, SourceSwitch, VideoControl, VideoSource
from .service_types import (
    EVENT_PAGE_LIMIT, ActiveVoiceTurn, BatchResult, ChatInput, DecisionRecord, EventOrder, FeedbackInput, Health,
    IngestBatch, IngestEvent, IngestResult, InputEventPage, MemoryText, Payload, PerceptionStatus, ProbeInput, ProbeOptions,
    ProbeQuestion, ProfileEntry, ProfileRebuild, ProfileVersion, ProfileVersionSummary, ProposalResult,
    RecordID, ServiceSettings, SessionRecord, SessionResult, Snapshot, StartInput, StreamEvent, TurnID,
    VoiceSelftestInput, VoiceSelftestResult, VoiceTurnId, WakeInput, WakeStatus,
)

DASHBOARD_ROOT = Path(__file__).resolve().parents[3] / "web" / "dist"
PageLimit = Annotated[int, Query(ge=1, le=EVENT_PAGE_LIMIT)]
Timestamp = Annotated[int | None, Query(ge=0, le=MAX_TS_MS)]
BeforeSequence = Annotated[int | None, Query(ge=1, le=2**63 - 1)]
ActionCursor = Annotated[str | None, Query(pattern=r"^[0-9]{1,19}\.[1-9][0-9]{0,18}$")]
StreamSequence = Annotated[int, Field(ge=0, le=2**63 - 1)]


class ServerError(Payload):
    detail: str


class ManualAction(Payload):
    target: Target
    kind: PanelKind


class DashboardConfig(Payload):
    video_preview_url: str | None
    manual_group: list[ManualAction]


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
    ):
        current = service()
        if after == "latest":
            cursor = current.store.latest_event_seq() if last_event_id is None else last_event_id
        else:
            cursor = max(after, last_event_id or 0)
        return StreamingResponse(
            subscribe(current, cursor), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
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
        current = service()
        current.store.answer_probe(probe_id, current.store.clock(), **payload.model_dump())
        return RecordID(record_id=probe_id)

    @app.get("/state", response_model=Snapshot)
    async def state():
        return service().snapshot()

    @app.get("/decisions", response_model=list[DecisionRecord])
    async def decisions(session_id: str | None = None):
        return service().decisions(session_id)

    @app.get("/decisions/{decision_id}", response_model=DecisionRecord)
    async def decision_detail(decision_id: str):
        item = service().decision(decision_id)
        if item is None:
            raise HTTPException(404, "unknown decision")
        return item

    @app.get("/health", response_model=Health)
    async def health():
        return service().health()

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

    @app.post("/chat", response_class=StreamingResponse)
    async def chat(payload: ChatInput):
        current = service()
        turn = current.chat.start(payload.message)
        return StreamingResponse(
            subscribe(current, 0, turn), media_type="text/event-stream",
            headers={"X-StudyMate-Turn-ID": str(turn), "Cache-Control": "no-cache"},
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
    ):
        current = service()
        if not current.db.execute("SELECT 1 FROM chat_turns WHERE turn_id=?", (turn_id,)).fetchone():
            raise HTTPException(404, "turn does not exist")
        return StreamingResponse(
            subscribe(current, max(after, last_event_id or 0), turn_id), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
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
            manual_group=[
                ManualAction(target=plan.target, kind=plan.kind)
                for plan in current.actions.plans("short_rest", default=True)
            ],
        )

    @app.get("/dashboard/preview-status", response_model=PreviewStatus)
    async def dashboard_preview_status(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await preview.read()

    @app.get("/dashboard/video-sources", response_model=SourceList)
    async def dashboard_video_sources(response: Response):
        response.headers["Cache-Control"] = "no-store"
        listing = await video.sources()
        if camera_url and not any(item.id == CAMERA_SOURCE_ID for item in listing.sources):
            listing.sources.append(
                VideoSource(id=CAMERA_SOURCE_ID, kind="http", value=endpoint(camera_url, "stream"), label="摄像头板"),
            )
        return listing

    @app.get("/dashboard/devices", response_model=DeviceView)
    async def dashboard_devices(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return service().devices.view()

    @app.get("/dashboard/actions", response_model=ActionPage)
    async def dashboard_actions(decision_id: str | None = None, cursor: ActionCursor = None, limit: PageLimit = 200):
        boundary = tuple(map(int, cursor.split("."))) if cursor is not None else None
        if boundary is not None and max(boundary) > 2**63 - 1:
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

    @app.get("/dashboard/perception-status", response_model=PerceptionStatus)
    async def dashboard_perception_status(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return service().perception_status()

    @app.post("/dashboard/perception/restart", response_model=PerceptionStatus)
    async def dashboard_perception_restart():
        return await service().perception.restart()

    @app.post("/dashboard/perception/enroll", response_model=Enrollment)
    async def dashboard_perception_enroll():
        return await video.enroll()

    if DASHBOARD_ROOT.is_dir():
        app.mount("/", StaticFiles(directory=DASHBOARD_ROOT, html=True), name="dashboard")

    return app
