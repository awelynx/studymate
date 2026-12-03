"""Status polling for the loopback-only perception preview."""

import asyncio
from ipaddress import ip_address
from time import monotonic
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import Field, ValidationError

from .service_types import Payload

POLL_SECONDS = 1


class PreviewStatus(Payload):
    configured: bool
    reachable: bool = False
    last_frame_ms: int | None = None
    age_ms: int | None = None
    stalled: bool = False


class PerceptionPreviewStatus(Payload):
    running: bool
    last_frame_ms: int | None = Field(ge=0)
    clients: int = Field(ge=0)


def status_url(video_url: str | None) -> str | None:
    if not video_url:
        return None
    try:
        parsed = urlsplit(video_url)
        host = parsed.hostname
        if parsed.scheme not in ("http", "https") or parsed.username is not None or not host or "%" in host:
            return None
        # Connect only to an IP literal. localhost is the IPv4 preview bind address.
        address = ip_address("127.0.0.1" if host == "localhost" else host)
        port = parsed.port
    except ValueError:
        return None
    if not address.is_loopback or port == 0:
        return None
    authority = str(address) if address.version == 4 else f"[{address}]"
    if port is not None:
        authority += f":{port}"
    return urlunsplit((parsed.scheme, authority, "/preview/status", "", ""))


class PreviewMonitor:
    def __init__(self, video_url, *, stall_seconds, clock):
        self.configured = bool(video_url)
        self.url = status_url(video_url)
        self.stall_ms = stall_seconds * 1000
        self.clock = clock
        self._lock = asyncio.Lock()
        self._cached = None
        self._expires_at = 0.0

    async def read(self) -> PreviewStatus:
        if self.url is None:
            return PreviewStatus(configured=self.configured)

        async with self._lock:
            if monotonic() >= self._expires_at:
                self._cached = await self._fetch()
                self._expires_at = monotonic() + POLL_SECONDS
            cached = self._cached

        if cached is None or not cached.running:
            return PreviewStatus(configured=True)
        last_frame_ms = cached.last_frame_ms
        age = max(0, self.clock() - last_frame_ms) if last_frame_ms is not None else None
        return PreviewStatus(
            configured=True, reachable=True, last_frame_ms=last_frame_ms,
            age_ms=age, stalled=age is not None and age > self.stall_ms,
        )

    async def _fetch(self) -> PerceptionPreviewStatus | None:
        try:
            async with asyncio.timeout(POLL_SECONDS), httpx.AsyncClient(
                timeout=POLL_SECONDS, trust_env=False, follow_redirects=False,
            ) as client:
                response = await client.get(self.url)
                response.raise_for_status()
                return PerceptionPreviewStatus.model_validate_json(response.content)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValidationError):
            return None
