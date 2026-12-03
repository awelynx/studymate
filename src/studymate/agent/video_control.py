"""Talk to the perception process on its local control port."""

import asyncio
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import Field, model_validator

from .service_types import EnrollmentResult, Payload, PerceptionEnrollment


SourceID = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_:-]{0,63}$")]
SwitchError = Literal[
    "unknown_source", "source_busy", "switch_timeout", "source_open_failed", "source_restore_failed",
    "invalid_source_request", "perception_unconfigured", "perception_unavailable",
]


class VideoSource(Payload):
    id: SourceID
    kind: Literal["camera", "file", "http"]
    value: int | str
    label: str

    @model_validator(mode="after")
    def public_value(self):
        if self.kind == "camera" and isinstance(self.value, int) and self.value >= 0:
            return self
        if self.kind == "file" and isinstance(self.value, str):
            return self
        if self.kind == "http" and isinstance(self.value, str):
            raw = self.value
            parts = urlsplit(raw if "://" in raw else f"http://{raw}")
            host = parts.hostname
            if host and parts.scheme in ("http", "https"):
                authority = f"[{host}]" if ":" in host else host
                if parts.port is not None:
                    authority += f":{parts.port}"
                self.value = authority + parts.path
                self.label = self.label.replace(raw, self.value) if raw else self.label
                return self
        raise ValueError("invalid video source value")


class SourceSelection(Payload):
    id: SourceID


class SourceList(Payload):
    reachable: bool
    sources: list[VideoSource] = Field(default_factory=list)
    current_id: SourceID | None = None
    switching: bool = False
    switching_to: SourceID | None = None
    error: SwitchError | None = None


class SourceSwitch(Payload):
    reachable: bool
    ok: bool = False
    current_id: SourceID | None = None
    error: SwitchError | None = None


class Enrollment(Payload):
    reachable: bool
    ok: bool = False
    error: Literal[
        "perception_unconfigured", "perception_unavailable", "enroll_timeout", "source_busy",
        "clear_timeout", "enrollment_clear_failed",
    ] | None = None


class EnrollmentRequest(Enrollment):
    enrollment_id: str


class EnrollmentState(Payload):
    observed_ms: int
    enrolled: bool
    enrollment: PerceptionEnrollment | None
    enrollment_reason: str | None


class EnrollmentObservation(EnrollmentState):
    attempt: EnrollmentResult


class VideoControl:
    def __init__(self, port: int | None, *, switch_timeout: float):
        self.port = port
        self.switch_timeout = switch_timeout

    async def sources(self) -> SourceList:
        return await self.request("GET", "/control/sources", SourceList)

    async def switch(self, selection: SourceSelection) -> SourceSwitch:
        return await self.request("POST", "/control/source", SourceSwitch, selection.model_dump())

    async def enroll(self, enrollment_id: str) -> EnrollmentRequest:
        result, active_id = await self.enrollment_request(
            "POST", 202, "enroll_timeout", headers={"X-StudyMate-Enrollment-Id": enrollment_id},
        )
        if result.error == "source_busy":
            if active_id is None or not re.fullmatch(r"[0-9a-f]{32}", active_id):
                return EnrollmentRequest(enrollment_id=enrollment_id, reachable=False, error="perception_unavailable")
            enrollment_id = active_id
        return EnrollmentRequest(enrollment_id=enrollment_id, **result.model_dump())

    async def clear_enrollment(self) -> Enrollment:
        result, _ = await self.enrollment_request("DELETE", 204, "clear_timeout")
        return result

    async def enrollment_request(self, method, success, timeout_error, **kwargs) -> tuple[Enrollment, str | None]:
        if self.port is None:
            return Enrollment(reachable=False, error="perception_unconfigured"), None
        try:
            response = await self.send(method, "/control/enroll", self.switch_timeout, **kwargs)
            if response.status_code == success:
                return Enrollment(reachable=True, ok=True), None
            if response.status_code == 503:
                return Enrollment(reachable=True, error="source_busy"), response.headers.get("X-StudyMate-Enrollment-Id")
            if method == "DELETE" and response.status_code == 500:
                return Enrollment(reachable=True, error="enrollment_clear_failed"), None
        except (TimeoutError, httpx.TimeoutException):
            return Enrollment(reachable=False, error=timeout_error), None
        except httpx.HTTPError:
            pass
        return Enrollment(reachable=False, error="perception_unavailable"), None

    async def enrollment_result(self, enrollment_id: str, *, cancel=False) -> EnrollmentObservation | None:
        if self.port is None:
            return None
        try:
            response = await self.send("DELETE" if cancel else "GET", f"/control/enroll/{enrollment_id}", 1)
            if response.status_code == 200:
                result = EnrollmentObservation.model_validate_json(response.content)
                if result.attempt.enrollment_id == enrollment_id:
                    return result
        except (TimeoutError, httpx.HTTPError, ValueError):
            pass
        return None

    async def send(self, method, path, timeout, **kwargs):
        async with asyncio.timeout(timeout), httpx.AsyncClient(
            timeout=None, trust_env=False, follow_redirects=False,
        ) as client:
            return await client.request(method, f"http://127.0.0.1:{self.port}{path}", **kwargs)

    async def request(self, method, path, model, payload=None):
        if self.port is None:
            return model(reachable=False, error="perception_unconfigured")
        switching = method == "POST"
        timeout = self.switch_timeout if switching else 2
        headers = {"X-StudyMate-Switch-Timeout-Seconds": str(timeout)} if switching else None
        try:
            response = await self.send(method, path, timeout, json=payload, headers=headers)
            if response.status_code in (200, 400, 404, 409, 503, 504):
                return model.model_validate({**response.json(), "reachable": True})
        except (TimeoutError, httpx.TimeoutException):
            if switching:
                return SourceSwitch(reachable=False, error="switch_timeout")
        except (httpx.HTTPError, ValueError, TypeError):
            pass
        return model(reachable=False, error="perception_unavailable")
