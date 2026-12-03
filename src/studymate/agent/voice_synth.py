"""Manage the isolated VoiceStudio process used for dynamic reply synthesis."""

import asyncio
from contextlib import ExitStack, suppress
import os
import signal

import httpx

from .voice_cache import MAX_BYTES, SYNTHESIS, convert_wav, select_voice_id, validate_pcm, voice_studio_environment


class VoiceSynth:
    def __init__(self, settings):
        self.name = settings.voice_name
        self.steps = settings.voice_dialogue_steps
        self.stack = ExitStack()
        self.process = self.client = self.voice_id = None

    async def start(self):
        try:
            staging = asyncio.create_task(asyncio.to_thread(self.stack.enter_context, voice_studio_environment()))
            try:
                command, directory, env, port = await asyncio.shield(staging)
            except asyncio.CancelledError:
                await asyncio.gather(staging, return_exceptions=True)
                raise
            self.process = await asyncio.create_subprocess_exec(
                *command, cwd=directory, env=env, start_new_session=True,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            self.client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30, trust_env=False)
            async with asyncio.timeout(30):
                while self.process.returncode is None:
                    try:
                        response = await self.client.get("/startup/progress", timeout=1)
                        status = response.json()["status"]
                    except (httpx.HTTPError, ValueError, KeyError):
                        status = "starting"
                    if status == "ready":
                        break
                    if status == "failed":
                        raise RuntimeError("VoiceStudio failed during startup")
                    await asyncio.sleep(0.2)
                else:
                    raise RuntimeError("VoiceStudio exited during startup")
            response = await self.client.get("/v1/audio/voices")
            response.raise_for_status()
            self.voice_id = select_voice_id(response.json(), self.name)
            await self.synthesize("All set.")
        except BaseException:
            await self.close()
            raise

    @property
    def ready(self):
        return self.voice_id is not None and self.process is not None and self.process.returncode is None

    async def synthesize(self, text):
        response = await self.client.post("/v1/audio/speech", json={
            **SYNTHESIS, "voice": self.voice_id, "input": text, "num_step": self.steps,
        })
        response.raise_for_status()
        pcm = await asyncio.to_thread(convert_wav, response.content)
        if len(pcm) > MAX_BYTES:
            return None
        validate_pcm(pcm)
        return pcm

    async def close(self):
        self.voice_id = None
        if self.client is not None:
            await self.client.aclose()
            self.client = None
        if self.process is not None:
            process, self.process = self.process, None
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            with suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), 2)
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
        self.stack.close()
