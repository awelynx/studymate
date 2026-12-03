import asyncio
from importlib.resources import files
import logging
import re
from typing import Literal

from pydantic import ValidationError

from .model import DialogueOutput, ModelError
from .service_types import MemoryText, Payload, ProfileProposal, StartInput
from .storage import encode

LOG = logging.getLogger(__name__)
SYSTEM = files(__package__).joinpath("chat_prompt.txt").read_text(encoding="utf-8")
SENTENCE = re.compile(r".+?(?:[。！？!?]+|\n+|(?<!\d)\.(?=\s|$)|$)", re.DOTALL)
TERMINAL_EVENTS = {"chat_end", "chat_error", "chat_cancel"}


class DialogueUnavailable(Exception):
    pass


class ProposalTool(Payload):
    source: Literal["chat", "user"]
    proposal: ProfileProposal


TOOLS = {
    "get_state": (Payload, "查当前状态。"),
    "get_today_sessions": (Payload, "查今天的会话和已经完成的小结。"),
    "get_profile": (Payload, "查个人画像和依据。"),
    "propose_profile": (
        ProposalTool,
        "提议新增、修改或淘汰画像。只有对方明确要求记住、修改或忘掉时才填 user，否则填 chat。"
        "依据包含具体记录编号。当前对话的用户消息编号见下文。",
    ),
    "start_study": (StartInput, "开始一段学习。目标分钟数和一句小目标可省略。"),
    "end_study": (Payload, "结束当前学习会话。"),
}

TOOL_SPEC = encode([
    {"name": name, "description": description, "arguments": schema.model_json_schema()}
    for name, (schema, description) in TOOLS.items()
])


class Chat:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.db = self.store.db
        self.model = service.model
        self.active: int | None = None
        self.jobs = set()
        self.active_job: asyncio.Task | None = None
        # A crash leaves an incomplete journal. Mark each such turn terminal before serving it.
        for row in self.db.execute("SELECT turn_id FROM chat_turns WHERE status='running'").fetchall():
            self.finish(row[0], "chat_error", {"code": "interrupted"})

    def start(self, message: str) -> int:
        if self.service.voice_dialogue.active is not None:
            raise DialogueUnavailable("voice_busy")
        if self.active is not None:
            raise ValueError("a chat turn is already running")
        if not message.strip():
            raise ValueError("message must not be blank")
        turn = self.open_turn(message, source="text")
        self.active = turn
        job = asyncio.create_task(self.run(turn, message))
        self.active_job = job
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)
        return turn

    def open_turn(self, message: str, *, source: str, conversation_id=None, number=None,
                  started_ms=None, session_at_start=None) -> int:
        if started_ms is None:
            started_ms = self.store.clock()
        with self.store.transaction():
            turn = self.db.execute(
                "INSERT INTO chat_turns(user_message,started_ms,status,source,conversation_id) VALUES(?,?,'running',?,?)",
                (message, started_ms, source, conversation_id),
            ).lastrowid
            data = {"message": message, "message_id": f"chat:{turn}", "source": source}
            if conversation_id is not None:
                data.update(conversation_id=conversation_id, turn=number)
            self.add(turn, "chat_start", data)
            if session_at_start is not None:
                self.db.execute("INSERT OR IGNORE INTO chat_turn_sessions "
                                "SELECT ?,session_id FROM sessions WHERE session_id=?", (turn, session_at_start))
        return turn

    def add(self, turn: int, kind: str, data: dict) -> int:
        session_id = self.service.session_id
        if session_id is not None:
            self.db.execute("INSERT OR IGNORE INTO chat_turn_sessions VALUES(?,?)", (turn, session_id))
        return self.store.add_stream(kind, data, session_id=session_id, turn_id=turn)

    def finish(self, turn: int, kind: str, data: dict) -> None:
        status = {"chat_end": "completed", "chat_cancel": "cancelled", "chat_error": "error"}[kind]
        self.db.execute(
            "UPDATE chat_turns SET status=?,reply=? WHERE turn_id=?", (status, data.get("reply"), turn),
        )
        self.add(turn, kind, data)
        if turn == self.active:
            self.active = self.active_job = None

    def cancel(self, turn: int) -> bool:
        if turn != self.active:
            return False
        job = self.active_job
        with self.store.transaction():
            self.finish(turn, "chat_cancel", {})
        if job is not None:
            job.cancel()
        return True

    async def close(self) -> None:
        if self.active is not None:
            self.cancel(self.active)
        if self.jobs:
            await asyncio.gather(*self.jobs, return_exceptions=True)

    def history(self):
        row = self.db.execute("SELECT through_turn,summary FROM chat_summary WHERE singleton=1").fetchone()
        through = row["through_turn"] if row else 0
        turns = [dict(turn) for turn in self.db.execute(
            "SELECT turn_id,user_message,reply FROM chat_turns "
            "WHERE status='completed' AND turn_id>? ORDER BY turn_id", (through,),
        )]
        return through, row["summary"] if row else "", turns

    async def compact(self, turn: int):
        through, previous, recent = self.history()
        # Leave room for the turn about to finish.
        expired = recent[:max(0, len(recent) - self.service.settings.retained_turns + 1)]
        if not expired:
            return None
        limit = self.service.settings.chat_summary_max_chars
        prompt = (
            f"在 {limit} 个字符内汇总这些较早的学习对话供后续对话参考。保留明示偏好、已执行操作和原记录编号，"
            "仅据给出的记录作答。\n"
            f"原摘要：{encode(previous)}\n待整理对话：{encode(expired)}"
        )
        try:
            result = await self.model.structured(prompt, MemoryText)
            summary = result.value.text
            if not summary.strip() or len(summary) > limit:
                raise ModelError("invalid_chat_summary")
        except (ModelError, ValidationError):
            last = expired[-1]
            excerpt = SENTENCE.search(last["user_message"])[0].strip()
            digest = f"chat:{last['turn_id']} 用户说：{excerpt}"[:limit]
            room = limit - len(digest) - 1
            summary = f"{previous[-room:]}\n{digest}" if previous and room > 0 else digest
        # Session deletion can change the evidence while the model is summarizing.
        if self.active != turn or self.history() != (through, previous, recent):
            return None
        return expired[-1]["turn_id"], summary

    def context(self, turn: int, message: str, steps: list[dict]) -> str:
        service = self.service
        _, summary, recent = self.history()
        _, profile = service.profile.context(service.session_id)
        return (
            f"{SYSTEM}\n个人画像：{profile}"
            f"\n今天的会话小结：{encode(service.today())}"
            f"\n当前状态：{service.snapshot(include_perception=False).model_dump_json()}"
            f"\n对话历史：{encode({'summary': summary, 'turns': recent[-service.settings.retained_turns:]})}"
            f"\n用户消息 chat:{turn}：{encode(message)}"
            f"\n可请求的 StudyMate 工具：{TOOL_SPEC}"
            "\n每一步仅返回 JSON。请求工具时 action=tool、arguments_json 是参数对象的 JSON 字符串、reply=null。"
            "最后回复时 action=reply、tool_name 和 arguments_json 均为 null。"
            f"\n本轮工具结果：{encode(steps)}"
        )

    def execute(self, turn: int, step: DialogueOutput) -> dict:
        schema, _ = TOOLS[step.tool_name]
        try:
            arguments = schema.model_validate_json(step.arguments_json)
        except ValidationError:
            if step.tool_name == "propose_profile":
                self.service.profile.reject_invalid_tool(step.arguments_json, self.service.session_id)
            return {"error": "invalid_tool_arguments"}
        service = self.service
        try:
            match step.tool_name:
                case "get_state":
                    return service.snapshot(include_perception=False).model_dump()
                case "get_today_sessions":
                    return {"sessions": service.today()}
                case "get_profile":
                    version, entries = service.profile.current(service.session_id)
                    return {"version": version, "entries": [entry.model_dump() for entry in entries]}
                case "propose_profile":
                    proposal = arguments.proposal.model_dump()
                    if arguments.source == "user" and f"chat:{turn}" not in proposal["evidence"]:
                        proposal["evidence"].append(f"chat:{turn}")
                    return service.profile.propose(proposal, arguments.source, session_id=service.session_id).model_dump()
                case "start_study":
                    return service.session("start", arguments).model_dump()
                case "end_study":
                    return service.session("stop").model_dump()
        except ValueError as error:
            return {"error": str(error)}

    async def run(self, turn: int, message: str) -> None:
        steps = []
        elapsed = []
        try:
            while self.active == turn:
                async for response in self.model.dialogue(self.context(turn, message, steps)):
                    break
                else:
                    raise ModelError("empty_model_output")
                if self.active != turn:
                    return
                step = response.value
                elapsed.append(response.elapsed_ms)
                if step.action == "reply":
                    for sentence in SENTENCE.findall(step.reply):
                        self.add(turn, "chat_text", {"text": sentence})
                        await asyncio.sleep(0)
                        if self.active != turn:
                            return
                    compacted = await self.compact(turn)
                    if self.active != turn:
                        return
                    with self.store.transaction():
                        if compacted:
                            self.db.execute(
                                "INSERT INTO chat_summary VALUES(1,?,?) ON CONFLICT(singleton) DO UPDATE SET "
                                "through_turn=excluded.through_turn,summary=excluded.summary", compacted,
                            )
                        self.finish(turn, "chat_end", {"reply": step.reply, "model_elapsed_ms": elapsed})
                    return
                if len(steps) >= self.service.settings.max_tool_rounds:
                    raise ModelError("tool_loop_limit")
                call = {"name": step.tool_name, "arguments_json": step.arguments_json}
                self.add(turn, "chat_tool_call", {**call, "model_elapsed_ms": response.elapsed_ms})
                result = self.execute(turn, step)
                self.add(turn, "chat_tool_result", {"name": step.tool_name, "result": result})
                steps.append({**call, "result": result})
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if self.active == turn:
                code = error.code if isinstance(error, ModelError) else "chat_failure"
                if not isinstance(error, ModelError):
                    LOG.error("Chat turn failed: %s", type(error).__name__)
                if isinstance(error, ModelError) and error.elapsed_ms is not None:
                    elapsed.append(error.elapsed_ms)
                with self.store.transaction():
                    self.finish(turn, "chat_error", {"code": code, "model_elapsed_ms": elapsed})
