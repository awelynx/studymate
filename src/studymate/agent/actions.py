"""Dispatch main-board actions and persist the dashboard's request and receipt stream."""

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass
from uuid import uuid4

import httpx
from pydantic import ValidationError

from .action_types import (
    ACTION_FIELDS, TARGETS, ActionPage, ActionRecord, ActionTestResult, BoardReceipt, default_action_map,
)
from .devices import endpoint
from .session_records import DECISION_QUERY
from .storage import encode
from .voice_cache import PCM_BYTES_PER_SECOND, scale_pcm

TIMEOUT_SECONDS = 3
POLL_SECONDS = 0.25
EXPIRY_MS = 30_000
MANUAL_INTERVAL_MS = 3_000

BOARD_ERRORS = {
    "busy", "expired", "invalid_params", "invalid_lines", "invalid_hold_s", "invalid_gesture", "invalid_sound",
    "invalid_kind", "invalid_volume", "invalid_expires_ms", "invalid_audio_length", "oled_missing",
    "servo_init_failed", "speaker_init_failed", "oled_write_failed", "servo_write_failed", "speaker_write_failed",
    "driver_deinit_failed", "audio_disconnected", "audio_timeout",
}


@dataclass(frozen=True)
class Plan:
    kind: str
    params: dict
    detail: str

    @property
    def target(self):
        return TARGETS[self.kind]


class ActionUnavailable(Exception):
    def __init__(self, error, retry_after_ms=None):
        super().__init__(error)
        self.error = error
        self.retry_after_ms = retry_after_ms


class Actions:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.db = service.db
        self.settings = service.settings
        self.tasks = set()
        self.active_groups = 0
        self.last_manual_ms = None

    def plans(self, name, *, default=False, target=None):
        group = (default_action_map() if default else self.settings.action_map)[name]
        plans = []
        for kind in ("display", "gesture", "sound"):
            params = getattr(group, kind)
            if params is not None and (target in (None, "all") or TARGETS[kind] == target):
                detail = "\n".join(params.lines) if kind == "display" else params.name
                fields = params.model_dump()
                if kind == "sound" and "volume" not in params.model_fields_set:
                    fields["volume"] = self.settings.chime_volume
                plans.append(Plan(kind, fields, detail))
        if target in (None, "all") and self.settings.voice_enabled and group.voice:
            plans.append(Plan("voice", {"text": group.voice, "volume": self.settings.voice_volume}, group.voice))
        return plans

    def board_error(self):
        board = self.service.devices.main
        if board.url is None or not self.settings.main_action_token:
            return "board_unconfigured"
        if board.state != "online":
            return "board_offline"
        return None

    def actuators(self):
        report = self.service.devices.main.report
        return (report.actuators or {}) if report else {}

    def initialized_targets(self):
        return {
            target for target, actuator in self.actuators().items()
            if target in TARGETS.values() and actuator.initialized
        }

    def dispatch(self, decision_id, action, variant):
        name = {"suggest_break": variant, "suggest_wrapup": "wrapup", "selfcheck": "selfcheck"}.get(action)
        if name not in self.settings.action_map:
            return
        group_id, plans = uuid4().hex, self.plans(name)
        if error := self.board_error():
            self.record_unavailable(group_id, plans, decision_id, "failed", error)
            return
        if not self.initialized_targets():
            self.record_unavailable(group_id, plans, decision_id, "skipped", "not_initialized")
            return
        task = asyncio.create_task(self.run_reminder(group_id, plans, decision_id, name))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def run_reminder(self, group_id, plans, decision_id, name):
        receipts = await self.run_group(group_id, plans, decision_id)
        self.service.voice.offer(decision_id, name, receipts)

    def recover_pending(self):
        for row in self.db.execute("SELECT action_id FROM hardware_actions WHERE result IS NULL").fetchall():
            self.finish(row[0], "failed", "interrupted")

    async def close(self):
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.recover_pending()

    def record_unavailable(self, group_id, plans, decision_id, result, error):
        for plan in plans:
            request = self.request(group_id, plan, decision_id)
            if request is None:
                break
            self.finish(request.action_id, result, error)

    async def test(self, payload):
        if error := self.board_error():
            raise ActionUnavailable(error)
        single_target = payload.target not in (None, "all")
        initialized = self.initialized_targets()
        if not initialized or (single_target and payload.target not in initialized):
            raise ActionUnavailable("not_initialized")
        plans = self.plans(payload.action or "short_rest", default=payload.action is None, target=payload.target)
        now = self.store.clock()
        if self.last_manual_ms is not None and now - self.last_manual_ms < MANUAL_INTERVAL_MS:
            raise ActionUnavailable("rate_limited", MANUAL_INTERVAL_MS - (now - self.last_manual_ms))
        if single_target and (self.active_groups or any(item.busy for item in self.actuators().values())):
            raise ActionUnavailable("busy")
        self.last_manual_ms = now
        group_id = uuid4().hex
        results = await self.run_group(group_id, plans, request_id=payload.request_id)
        return ActionTestResult(group_id=group_id, actions=results, min_interval_ms=MANUAL_INTERVAL_MS)

    def request(self, group_id, plan, decision_id, *, request_id=None):
        with self.store.transaction():
            if decision_id is not None:
                decision = self.db.execute("SELECT session_id FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()
                if decision is None:
                    return None
            action_id, now = uuid4().hex, self.store.clock()
            self.db.execute(
                "INSERT INTO hardware_actions(action_id,kind,target,group_id,params,detail,decision_id,ts_ms,request_id) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (action_id, plan.kind, plan.target, group_id, encode(plan.params), plan.detail, decision_id, now, request_id),
            )
            item = self.record(action_id)
            self.store.add_stream("action_result", item.model_dump(), session_id=decision[0] if decision_id else None)
            self.service.devices.pending_updates.add("main")
            return item

    def record(self, action_id):
        row = self.db.execute(f"SELECT {ACTION_FIELDS} FROM hardware_actions WHERE action_id=?", (action_id,)).fetchone()
        return ActionRecord.model_validate(dict(row)) if row else None

    def finish(self, action_id, result, error=None, written_bytes=None):
        session_id = None
        with self.store.transaction():
            now = self.store.clock()
            updated = self.db.execute(
                "UPDATE hardware_actions SET result=?,error=?,completed_ms=?,written_bytes=? "
                "WHERE action_id=? AND result IS NULL",
                (result, error, now, written_bytes, action_id),
            ).rowcount
            if not updated:
                return None
            item = self.record(action_id)
            if item.decision_id:
                if result == "ok":
                    self.db.execute(
                        "INSERT OR IGNORE INTO outputs(output_id,ts_ms,channel) VALUES(?,?,'main_board')",
                        (item.decision_id, now),
                    )
                decision = self.db.execute(DECISION_QUERY + " WHERE d.decision_id=?", (item.decision_id,)).fetchone()
                session_id = decision["session_id"]
            self.store.add_stream("action_result", item.model_dump(), session_id=session_id)
            if item.decision_id:
                self.service.publish_decision(decision)
        if result != "skipped":
            self.service.devices.action_finished(item.target, now, rejected_busy=error == "busy")
        if session_id and self.db.execute("SELECT 1 FROM session_records WHERE session_id=?", (session_id,)).fetchone():
            self.service.recalculate(session_id)
        return item

    def view(self, limit, cursor=None, decision_id=None):
        clauses, args = [], []
        if decision_id is not None:
            clauses.append("decision_id=?")
            args.append(decision_id)
        if cursor is not None:
            clauses.append("(ts_ms,seq) < (?,?)")
            args.extend(cursor)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self.db.execute(
            f"SELECT seq,{ACTION_FIELDS} FROM hardware_actions{where} ORDER BY ts_ms DESC,seq DESC LIMIT ?",
            (*args, limit + 1),
        ).fetchall()
        last = rows[limit - 1] if len(rows) > limit else None
        return ActionPage(
            as_of_seq=self.store.latest_event_seq(),
            actions=[ActionRecord.model_validate({key: row[key] for key in row.keys() if key != "seq"}) for row in rows[:limit]],
            next_cursor=f"{last['ts_ms']}.{last['seq']}" if last is not None else None,
        )

    async def run_group(self, group_id, plans, decision_id=None, *, request_id=None):
        self.active_groups += 1
        try:
            results = []
            async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, trust_env=False, follow_redirects=False) as client:
                for plan in plans:
                    request = self.request(group_id, plan, decision_id, request_id=request_id)
                    if request is None:
                        break
                    if error := self.board_error():
                        receipt = self.finish(request.action_id, "failed", error)
                    elif plan.target not in self.initialized_targets():
                        receipt = self.finish(request.action_id, "skipped", "not_initialized")
                    else:
                        try:
                            playback = self.service.voice.audio_gate if plan.kind in ("sound", "voice") else nullcontext()
                            async with asyncio.timeout(request.timeout_ms / 1000), playback:
                                result, error, written = await self.send(client, request.action_id, plan)
                        except TimeoutError:
                            result, error, written = "timeout", "timeout", None
                        receipt = self.finish(request.action_id, result, error, written)
                    if receipt is None:
                        break
                    results.append(receipt)
            return results
        finally:
            self.active_groups -= 1

    async def send(self, client, action_id, plan, *, voice_pcm=None):
        url = self.service.devices.main.url
        headers = {"X-StudyMate-Token": self.settings.main_action_token.get_secret_value()}
        kind = "audio" if plan.kind == "voice" else plan.kind
        if kind == "audio":
            raw = voice_pcm if voice_pcm is not None else self.service.voice.cache.read(plan.params["text"])
            if raw is None:
                return "skipped", "voice_cache_missing", None
            pcm = scale_pcm(raw, plan.params["volume"])
            headers.update({"X-Action-ID": action_id, "X-Expires-Ms": str(EXPIRY_MS),
                            "Content-Length": str(len(pcm)), "Content-Type": "application/octet-stream"})
            # The board acknowledges after draining I2S, and applies backpressure while playing.
            budget = TIMEOUT_SECONDS + len(pcm) / PCM_BYTES_PER_SECOND
            payload = {"content": pcm, "timeout": httpx.Timeout(TIMEOUT_SECONDS, read=budget, write=budget)}
        else:
            payload = {"json": {"id": action_id, "kind": kind, "params": plan.params, "expires_ms": EXPIRY_MS}}

        try:
            async with asyncio.timeout(EXPIRY_MS / 1000):
                response = await client.post(endpoint(url, "audio" if kind == "audio" else "action"), headers=headers, **payload)
                while True:
                    if response.status_code == 401:
                        return "failed", "unauthorized", None
                    response.raise_for_status()
                    receipt = BoardReceipt.model_validate(response.json())
                    if receipt.id != action_id or receipt.kind != kind:
                        return "failed", "invalid_receipt", None
                    if receipt.result != "accepted":
                        break
                    await asyncio.sleep(POLL_SECONDS)
                    response = await client.get(endpoint(url, f"action/{action_id}"))
        except (httpx.TimeoutException, TimeoutError):
            return "timeout", "timeout", None
        except httpx.ConnectError:
            return "failed", "board_offline", None
        except httpx.HTTPError:
            return "failed", "http_error", None
        except (ValidationError, ValueError):
            return "failed", "invalid_receipt", None

        if receipt.result == "done":
            if kind == "audio" and receipt.written_bytes != len(pcm):
                return "failed", "short_i2s_write", receipt.written_bytes
            return "ok", None, receipt.written_bytes
        error = receipt.result if receipt.result in ("busy", "expired") else (
            receipt.reason if receipt.reason in BOARD_ERRORS else "board_error"
        )
        return "failed", error, receipt.written_bytes
