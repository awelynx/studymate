import asyncio
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import shutil
import signal
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Literal, Protocol

from pydantic import BaseModel, ValidationError, model_validator

from .service_types import Payload, ServiceSettings
from .storage import encode

LOG = logging.getLogger(__name__)
CLI_INSTRUCTIONS = "只根据以下给出的内容作答。不要运行任何命令，不要读写文件，不要联网。"
TOOL_NAMES = Literal[
    "get_state", "get_today_sessions", "get_profile", "propose_profile", "start_study", "end_study",
]


class DialogueOutput(Payload):
    action: Literal["tool", "reply"]
    tool_name: TOOL_NAMES | None
    arguments_json: str | None
    reply: str | None

    @model_validator(mode="after")
    def check_action(self):
        if self.action == "tool" and self.tool_name and self.arguments_json is not None and self.reply is None:
            return self
        if self.action == "reply" and self.tool_name is None and self.arguments_json is None and self.reply and self.reply.strip():
            return self
        raise ValueError("expected exactly one tool call or a nonempty reply")


class ModelError(Exception):
    def __init__(self, code: str, *, elapsed_ms: int | None = None):
        super().__init__(code)
        self.code = code
        self.elapsed_ms = elapsed_ms


class ProcessTimeout(ModelError):
    def __init__(self, exit_code: int, stderr: bytes, elapsed_ms: int):
        super().__init__("codex_timeout", elapsed_ms=elapsed_ms)
        self.exit_code = exit_code
        self.stderr = stderr


@dataclass(frozen=True)
class Call[T: BaseModel]:
    value: T
    elapsed_ms: int


class Model(Protocol):
    backend: str
    name: str | None
    fallback_reason: str | None

    def dialogue(self, prompt: str) -> AsyncIterator[Call[DialogueOutput]]: ...

    async def structured[T: BaseModel](self, prompt: str, schema: type[T]) -> Call[T]: ...


class CodexCliProvider:
    backend = "codex_cli"
    fallback_reason = None

    def __init__(self, executable: str, settings: ServiceSettings):
        self.executable = executable
        self.settings = settings
        self.name = settings.model

    async def dialogue(self, prompt: str) -> AsyncIterator[Call[DialogueOutput]]:
        yield await self.structured(prompt, DialogueOutput)

    async def structured[T: BaseModel](self, prompt: str, schema: type[T]) -> Call[T]:
        with TemporaryDirectory(prefix="studymate-codex-") as path:
            scratch = Path(path)
            workspace = scratch / "workspace"
            workspace.mkdir()
            schema_path = scratch / "schema.json"
            output_path = scratch / "result.json"
            schema_path.write_text(encode(schema.model_json_schema()), encoding="utf-8")
            args = [
                self.executable, "exec", "--sandbox", "read-only", "--ephemeral",
                "--skip-git-repo-check", "-C", str(workspace), "--output-schema", str(schema_path),
                "-o", str(output_path), "--json", "--color", "never",
                "--disable", "shell_tool", "-c", 'web_search="disabled"', "-c", "mcp_servers={}",
                "-c", 'approval_policy="never"',
                "-c", f"model_reasoning_effort={encode(self.settings.reasoning_effort)}",
            ]
            if self.name is not None:
                args.extend(("--model", self.name))
            instructions = f"{CLI_INSTRUCTIONS}\n\n{prompt}"
            started = monotonic()
            try:
                process, stderr = await run_process(
                    [*args, "-"], workspace, instructions.encode(), self.settings.model_timeout_seconds,
                )
            except ProcessTimeout as error:
                self.log_failure(error.exit_code, error.stderr, instructions)
                raise ModelError(error.code, elapsed_ms=error.elapsed_ms) from None
            elapsed = round((monotonic() - started) * 1000)
            if process.returncode:
                self.log_failure(process.returncode, stderr, instructions)
                raise ModelError("codex_exit", elapsed_ms=elapsed)
            try:
                return Call(schema.model_validate_json(output_path.read_bytes()), elapsed)
            except (OSError, ValidationError):
                self.log_failure(process.returncode, stderr, instructions)
                raise ModelError("codex_invalid_output", elapsed_ms=elapsed) from None

    def log_failure(self, exit_code: int, stderr: bytes, prompt: str) -> None:
        line_count = self.settings.model_stderr_lines
        lines = stderr.decode(errors="replace").splitlines()[-line_count:] if line_count else []
        prompt_lines = {line.strip() for line in prompt.splitlines() if line.strip()}
        safe_lines = []
        for line in lines:
            if any(part in line for part in prompt_lines) or "prompt" in line.lower():
                safe_lines.append("[redacted]")
                continue
            line = re.sub(r'(?i)(bearer\s+|(?:api[_ -]?key|token|authorization)\s*[:=]\s*)\S+', r'\1[redacted]', line)
            safe_lines.append(line)
        LOG.warning("Codex CLI exit=%s stderr_tail=%r", exit_code, safe_lines)


async def run_process(
    args: list[str], cwd: Path, data: bytes | None, timeout_seconds: float,
) -> tuple[asyncio.subprocess.Process, bytes]:
    started = monotonic()
    # Shield spawn so a cancellation during fork/exec still has a process group to reap.
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *args, cwd=cwd, stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, start_new_session=True,
    ))
    try:
        process = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        try:
            process = await spawn
        except OSError:
            pass
        else:
            kill_group(process)
            await process.communicate()
        raise
    except OSError:
        raise ModelError("codex_unavailable") from None
    communication = asyncio.create_task(process.communicate(data))
    try:
        async with asyncio.timeout(timeout_seconds):
            _, stderr = await asyncio.shield(communication)
    except TimeoutError:
        kill_group(process)
        _, stderr = await communication
        raise ProcessTimeout(process.returncode, stderr, round((monotonic() - started) * 1000)) from None
    except asyncio.CancelledError:
        kill_group(process)
        await communication
        raise
    return process, stderr


def kill_group(process: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class FakeProvider:
    backend = "fake"
    name = "fake"

    def __init__(self, *, dialogue=(), structured=(), fallback_reason: str | None = None):
        self.steps = deque(dialogue)
        self.responses = deque(structured)
        self.fallback_reason = fallback_reason

    async def dialogue(self, prompt: str) -> AsyncIterator[Call[DialogueOutput]]:
        if self.steps:
            step = self.steps.popleft()
        elif prompt.endswith("本轮工具结果：[]"):
            step = {"action": "tool", "tool_name": "get_state", "arguments_json": "{}", "reply": None}
        else:
            step = {
                "action": "reply", "tool_name": None, "arguments_json": None,
                "reply": "我已读取当前状态。现在运行的是离线演示。",
            }
        if isinstance(step, Exception):
            raise step
        yield Call(DialogueOutput.model_validate(step), 0)

    async def structured[T: BaseModel](self, prompt: str, schema: type[T]) -> Call[T]:
        if not self.responses:
            raise ModelError("fake_model")
        result = self.responses.popleft()
        if isinstance(result, Exception):
            raise result
        return Call(schema.model_validate(result), 0)


async def select_model(settings: ServiceSettings, *, force_fake: bool = False) -> Model:
    if force_fake:
        return FakeProvider(fallback_reason="forced")
    executable = shutil.which("codex")
    if executable is None:
        return FakeProvider(fallback_reason="codex_unavailable")
    # The CLI owns credential resolution. Never read the credential store ourselves.
    with TemporaryDirectory(prefix="studymate-codex-status-") as path:
        try:
            status, _ = await run_process(
                [executable, "login", "status"], Path(path), None, settings.model_timeout_seconds,
            )
        except ModelError as error:
            return FakeProvider(fallback_reason=error.code)
    if status.returncode:
        return FakeProvider(fallback_reason="codex_not_logged_in")
    return CodexCliProvider(executable, settings)
