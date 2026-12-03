"""Poll the authenticated main-board tap queue and dispatch events in order."""

import asyncio
import logging
from time import monotonic
from typing import Literal
from uuid import uuid4

import httpx
from pydantic import Field, ValidationError

from .actions import INTERACTION_NOTICE_SECONDS, Plan
from .chat import DialogueUnavailable
from .devices import endpoint
from .service_types import Payload, TapEvent

LOG = logging.getLogger(__name__)
POLL_SECONDS = 0.2
QUEUE_LIMIT = 16


class Tap(Payload):
    seq: int = Field(gt=0)
    board_ms: int = Field(ge=0)
    kind: Literal["single", "double"]


class TapBatch(Payload):
    boot_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    board_ms: int = Field(ge=0)
    events: list[Tap] = Field(max_length=QUEUE_LIMIT)


class TapPoller:
    def __init__(self, service):
        self.service = service
        self.queue = asyncio.Queue(maxsize=QUEUE_LIMIT)
        self.boot_id, self.seq = service.db.execute(
            "SELECT tap_boot_id,tap_seq FROM interaction_settings WHERE id=1",
        ).fetchone()

    async def run(self):
        token = self.service.settings.main_action_token.get_secret_value()
        headers = {"X-StudyMate-Token": token}
        async with httpx.AsyncClient(timeout=POLL_SECONDS, trust_env=False) as client, asyncio.TaskGroup() as tasks:
            tasks.create_task(self.dispatch())
            due = monotonic()
            while True:
                await self.poll(client, headers)
                due = max(due + POLL_SECONDS, monotonic())
                await asyncio.sleep(max(0, due - monotonic()))

    async def poll(self, client, headers):
        params = {"after": self.seq}
        if self.boot_id is not None:
            params["boot_id"] = self.boot_id
        try:
            response = await client.get(endpoint(self.service.devices.main.url, "taps"), headers=headers, params=params)
            response.raise_for_status()
            batch = TapBatch.model_validate_json(response.content)
        except (httpx.HTTPError, ValidationError):
            return
        received_ms = self.service.store.clock()
        if batch.boot_id != self.boot_id:
            self.boot_id, self.seq = batch.boot_id, 0
        for event in sorted(batch.events, key=lambda item: item.seq):
            if event.seq <= self.seq or event.board_ms > batch.board_ms:
                continue
            if self.queue.full():
                break
            if event.seq > self.seq + 1:
                LOG.warning("Main-board tap queue missed %d events", event.seq - self.seq - 1)
            event_ms = max(0, received_ms - (batch.board_ms - event.board_ms))
            self.queue.put_nowait((batch.boot_id, event, event_ms))
            self.seq = event.seq

    async def dispatch(self):
        while True:
            boot_id, event, ts_ms = await self.queue.get()
            fields = {"tap_id": f"{boot_id}:{event.seq}", "kind": event.kind, "ts_ms": ts_ms, "device_ms": event.board_ms}
            if event.kind == "double":
                mode = "buddy" if self.service.interaction_mode == "focus" else "focus"
                self.service.set_interaction_mode(
                    mode, source="tap", tap_cursor=(boot_id, event.seq),
                    tap_event=TapEvent(effect="mode_switch", target_mode=mode, **fields),
                )
            else:
                self.service.db.execute(
                    "UPDATE interaction_settings SET tap_boot_id=?,tap_seq=? WHERE id=1", (boot_id, event.seq),
                )
                try:
                    effect, conversation_id, reason = await self.toggle_conversation()
                except asyncio.CancelledError:
                    self.publish(TapEvent(effect="ignored", reason="interrupted", **fields))
                    raise
                except Exception:
                    LOG.exception("Tap conversation action failed")
                    effect, conversation_id, reason = "ignored", None, "conversation_error"
                self.publish(TapEvent(effect=effect, conversation_id=conversation_id, reason=reason, **fields))

    def publish(self, tap):
        self.service.store.add_stream("tap", tap.model_dump(exclude_none=True), ts_ms=tap.ts_ms)

    async def toggle_conversation(self):
        conversation = self.service.voice_conversation
        try:
            if conversation.active is not None:
                ended = await conversation.stop()
                return "conversation_stop", ended["conversation_id"], None
            started = await conversation.start(trigger="tap", show_listening=True)
            return "conversation_start", started.conversation_id, None
        except DialogueUnavailable as error:
            reason = {
                "voice_input_unavailable": "Mic unavailable",
                "microphone_permission_denied": "Mic denied",
                "voice_busy": "Voice busy",
                "voice_window_active": "Voice busy",
                "selftest_active": "Mic test active",
                "conversation_active": "Voice busy",
                "cloud_cap_reached": "Voice limit",
            }.get(str(error), "Voice not ready")
            plan = Plan("display", {"lines": [reason], "hold_s": INTERACTION_NOTICE_SECONDS}, reason)
            self.service.actions.start_task(self.service.actions.run_group(uuid4().hex, [plan]))
            return "ignored", None, str(error)
