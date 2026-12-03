import json
from pathlib import Path
import sys

import httpx
import uvicorn


def show_turn(response: httpx.Response) -> None:
    for line in response.iter_lines():
        if not line.startswith("data: "):
            continue
        event = json.loads(line[6:])
        if event["kind"] == "chat_text":
            print(event["data"]["text"], end="", flush=True)
        elif event["kind"] == "chat_tool_call":
            print(f"[工具 {event['data']['name']}]", file=sys.stderr, flush=True)
        elif event["kind"] == "chat_error":
            print(f"\n[对话失败 {event['data']['code']}]", file=sys.stderr, flush=True)
        elif event["kind"] == "chat_cancel":
            print("\n[已取消]", file=sys.stderr, flush=True)
        elif event["kind"] == "chat_end":
            print(flush=True)


def terminal_chat(client: httpx.Client) -> None:
    while True:
        try:
            message = input("你 > " if sys.stdin.isatty() else "")
        except (EOFError, KeyboardInterrupt):
            return
        if not message.strip():
            continue
        turn = None
        try:
            with client.stream("POST", "/chat", json={"message": message}) as response:
                response.raise_for_status()
                turn = int(response.headers["X-StudyMate-Turn-ID"])
                show_turn(response)
        except KeyboardInterrupt:
            if turn is not None:
                response = client.post(f"/chat/turns/{turn}/cancel")
                if response.is_success:
                    print("\n[已取消]", file=sys.stderr, flush=True)


class StudyMateServer(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started:
            self.config.app.state.service.perception.start()

    async def shutdown(self, sockets=None):
        await self.config.app.state.service.close_streams()
        await super().shutdown(sockets=sockets)


def voice_selftest(port, volume):
    from .service_types import VoiceSelftestInput, VoiceSelftestResult

    payload = VoiceSelftestInput(volume=volume)
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=90, trust_env=False) as client:
        try:
            response = client.post("/voice/selftest", json=payload.model_dump())
        except httpx.RequestError as error:
            raise ValueError(f"voice selftest service request failed ({type(error).__name__})") from None
        if not response.is_success:
            raise ValueError(f"voice selftest rejected: {response.json().get('detail', response.status_code)}")
    result = VoiceSelftestResult.model_validate_json(response.content)
    print(result.model_dump_json())
    return 0 if result.passed else 1


def voice_command(port, args):
    if args.voice_action == "selftest":
        return voice_selftest(port, args.volume)

    def send(client, verb, voice_turn_id=None):
        payload = {"voice_turn_id": voice_turn_id} if voice_turn_id is not None else None
        try:
            response = client.post(f"/voice/turn/{verb}", json=payload)
        except httpx.RequestError as error:
            raise ValueError(f"voice service request failed ({type(error).__name__})") from None
        if not response.is_success:
            raise ValueError(f"voice request rejected: {response.json().get('detail', response.status_code)}")
        return response.json()

    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=6, trust_env=False) as client:
        if args.voice_action == "talk":
            started = send(client, "start")
            try:
                input("Speak now. Press Enter to stop recording.\n")
            finally:
                response = send(client, "stop", started["voice_turn_id"])
        else:
            response = send(client, args.voice_action, getattr(args, "voice_turn_id", None))
        print(json.dumps(response))
        return 0


def rollback_adapter(port, version):
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=6, trust_env=False) as client:
        try:
            response = client.post("/decision-model/rollback", json={"version": version, "source": "cli"})
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise ValueError(f"adapter rollback returned HTTP {error.response.status_code}") from None
        except httpx.RequestError as error:
            raise ValueError(f"adapter rollback request failed ({type(error).__name__})") from None
    print(json.dumps(response.json()))


def service_command(args) -> None:
    from .service import load_service_settings

    settings = load_service_settings(args.service_config, port=args.port)
    if args.command == "serve":
        from .config import load_config
        from .http_service import create_app

        if args.no_perception:
            settings = settings.without_perception()
        config = load_config(args.config)
        app = create_app(args.db, config=config, settings=settings, mode=args.mode, force_fake=args.fake,
                         defer_perception_start=True)

        server = StudyMateServer(uvicorn.Config(
            app, host="127.0.0.1", port=settings.port,
            timeout_graceful_shutdown=settings.shutdown_grace_seconds,
        ))
        server.run()
        return
    with httpx.Client(base_url=f"http://127.0.0.1:{settings.port}", timeout=None, trust_env=False) as client:
        try:
            if args.command == "chat":
                terminal_chat(client)
                return
            if args.command == "rebuild-profile":
                response = client.post("/profile/rebuild")
            elif args.command == "perception":
                response = client.delete("/dashboard/perception/enroll", timeout=settings.video_source_switch_timeout_seconds + 2)
                if response.is_success and not response.json()["ok"]:
                    raise ValueError(f"enrollment clear failed: {response.json()['error']}")
            elif args.command == "recompute":
                response = client.post(f"/records/{args.session_id}/recompute")
            elif args.session_id is not None:
                response = client.get(f"/records/{args.session_id}")
            else:
                response = client.get("/records", params={"day": args.day})
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise ValueError(f"service returned HTTP {error.response.status_code}") from None
        except httpx.RequestError as error:
            raise ValueError(f"service request failed ({type(error).__name__})") from None
    content = json.dumps(response.json(), ensure_ascii=False, indent=2) + "\n"
    output = getattr(args, "output", None)
    if output is None:
        sys.stdout.write(content)
    else:
        Path(output).write_text(content, encoding="utf-8")
