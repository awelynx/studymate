"""Isolated live reminder rehearsal: real outputs, explicitly labelled fixture inputs.

Run from the repository root. Keep the normal hardware panel on port 8710.
Serve this panel on 8711, then run one round at a time while watching the robot.
No camera, microphone, speech synthesis, firmware upload, or wiring changes.
"""

import argparse
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import urllib.error
import urllib.request

from studymate.agent.device_find import local_config


def request(base, path, payload=None, timeout=8):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(base.rstrip("/") + path, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.load(response)


def make_settings():
    from studymate.agent.service import load_service_settings
    from studymate.agent.service_types import ServiceSettings

    devices = local_config()
    if not devices.get("main_url") or not devices.get("main_action_token"):
        raise RuntimeError("Missing private data/local/devices.toml; sync the existing board credentials first")
    demo = load_service_settings("examples/demo-service.toml")
    groups = {name: group.model_copy(deep=True) for name, group in demo.action_map.items()}
    for group in groups.values():
        if group.display:
            group.display.hold_s = 15.0
        if group.gesture:
            group.gesture.hold_s = 1.0
    return ServiceSettings(
        config_profile="demo", main_url=devices["main_url"],
        main_action_token=devices["main_action_token"], camera_url=None,
        environment_source="http", personal_source="http", perception_managed=False,
        voice_enabled=False, chime_volume=0.02, voice_volume=0.02,
        action_map=groups, agent={"probes": {"count": 0}}, timezone="America/New_York",
    )


def create_rehearsal_app(settings, db):
    import httpx
    from studymate.agent import actions
    from studymate.agent.http_service import create_app

    app = create_app(db, settings=settings,
                     force_fake=True, mode="live", defer_perception_start=True)
    normal_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def bench_network_timeout():
        # Campus Wi-Fi took 4.3 s for a successful OLED request. This
        # standalone process gets more network tolerance; normal panels keep
        # their default. Existing per-action total deadlines still apply.
        previous = actions.TIMEOUT_SECONDS
        actions.TIMEOUT_SECONDS = 8.0
        try:
            yield
        finally:
            actions.TIMEOUT_SECONDS = previous

    @asynccontextmanager
    async def output_board_lifespan(app):
        async with bench_network_timeout(), normal_lifespan(app):
            # The normal app enables boards only with environment_source=device.
            # Explicitly attach outputs for this isolated fixture-input harness;
            # poll status only, so real readings never overwrite labelled fixtures.
            devices = app.state.service.devices
            devices.main.url = settings.main_url
            async with httpx.AsyncClient(trust_env=False) as wire:
                await devices.read(wire, devices.main, "status")

                async def monitor():
                    while True:
                        await asyncio.sleep(5)
                        await devices.read(wire, devices.main, "status")

                task = asyncio.create_task(monitor())
                try:
                    yield
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    app.router.lifespan_context = output_board_lifespan
    return app


def serve(args):
    import uvicorn
    from studymate.agent.service_cli import StudyMateServer

    Path("data/local").mkdir(parents=True, exist_ok=True)
    app = create_rehearsal_app(make_settings(), "data/local/reminder-rehearsal.sqlite3")
    print("REHEARSAL: live physical outputs; fixture sessions are labelled simulated.", flush=True)
    print("Real-sensor panel remains on 8710; this rehearsal panel uses 8711.", flush=True)
    StudyMateServer(uvicorn.Config(app, host="127.0.0.1", port=8711)).run()


def perception(activity, since):
    return {
        "source": "studymate_perception", "schema_version": 1,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "online": True, "activity": activity, "raw_activity": activity,
        "decision_ready": True, "transition_pending": False,
        "state_duration_seconds": int(time.monotonic() - since),
        "reason": "labelled_reminder_rehearsal", "data_origin": "simulated",
    }


def environment(args, main_url):
    now = time.time_ns() // 1_000_000
    if args.environment == "real":
        reading = request(main_url, "/reading")
        if reading.get("status") != "valid" or reading.get("age_ms", 999999) > 120_000:
            raise RuntimeError("Real SCD40 reading is unavailable or stale; no replacement value was used")
        return dict(type="EnvReading", event_id=f"rehearsal-real:{now}", source="main_real_relay",
                    ts_ms=now - reading.get("age_ms", 0), data_origin="real", status="valid",
                    **{key: reading[key] for key in ("co2_ppm", "temperature_c", "humidity_pct")})
    return dict(type="EnvReading", event_id=f"rehearsal-fixture:{now}", source="rehearsal_fixture",
                ts_ms=now, data_origin="simulated", status="valid", co2_ppm=args.co2_ppm,
                temperature_c=24.0, humidity_pct=40.0)


def run_round(args):
    base = "http://127.0.0.1:8711"
    health = request(base, "/health")
    if health["mode"] != "live" or health["decision_backend"] != "xgboost":
        raise RuntimeError("Rehearsal requires live mode and the actual XGBoost decision model")
    if request(base, "/state")["session_id"] is not None:
        raise RuntimeError("A rehearsal session is already running; finish it before another round")
    mode = args.mode
    request(base, "/interaction-mode", {"interaction_mode": mode, "source": "panel"})
    time.sleep(3)  # Let the explicit mode-change cue finish before counting decision outputs.
    origin = "REAL_CO2" if args.environment == "real" else f"SIMULATED_CO2_{args.co2_ppm:g}ppm"
    note = f"联调 {mode}｜模拟学习状态｜{origin}｜真实硬件输出，提示音 2%"
    main_url = local_config()["main_url"]
    first = environment(args, main_url)  # Validate the sensor before starting a session.
    session_id = None
    report = {"note": note, "mode": mode, "environment_origin": first["data_origin"],
              "co2_ppm": first["co2_ppm"], "voice_enabled": False, "chime_volume": 0.02,
              "scenario": args.scenario, "activity_origin": "simulated"}
    print(note, flush=True)
    try:
        # A just-ended round can leave a still-fresh pause in memory. Replace
        # it BEFORE start, which itself ticks the decision engine immediately.
        for event in (first, perception("screen_study", time.monotonic())):
            answer = request(base, "/events", event)
            if answer["status"] != "accepted":
                raise RuntimeError(f"Initial input rejected: {answer.get('reason')}")
        session_id = request(base, "/sessions/start", {
            "goal_minutes": 25.0, "note": note, "data_origin": "simulated",
        })["session_id"]
        report["session_id"] = session_id
        started = time.monotonic()
        next_environment = started + 4
        pause_since = started + 8
        selected = None
        decisions = []
        while time.monotonic() - started < args.seconds:
            now = time.monotonic()
            if now >= next_environment:
                event = environment(args, main_url)
                answer = request(base, "/events", event)
                if answer["status"] != "accepted":
                    raise RuntimeError(f"Environment input rejected: {answer.get('reason')}")
                next_environment = now + 4
            activity = "screen_study" if args.scenario == "engaged" or now < pause_since else "pause"
            answer = request(base, "/events", perception(activity, started if activity == "screen_study" else pause_since))
            if answer["status"] != "accepted":
                raise RuntimeError(f"Activity input rejected: {answer.get('reason')}")
            decisions = request(base, f"/decisions?session_id={session_id}")
            # emitted becomes true only after a successful board receipt. A
            # failed output is still a decision to inspect, never a quiet pass.
            selected = next((d for d in reversed(decisions)
                             if d.get("action") in ("suggest_break", "suggest_wrapup", "selfcheck")), None)
            if selected:
                break
            time.sleep(1)
        if selected:
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                selected = request(base, "/decisions/" + selected["decision_id"])
                if selected.get("actions") and all(a.get("result") is not None for a in selected["actions"]):
                    break
                time.sleep(.5)
            report["decision"] = selected
            actions = selected.get("actions", [])
            expected = ["display"] if mode == "focus" else ["display", "gesture", "sound"]
            report["passed"] = (
                args.scenario == "pause" and selected.get("variant") == "ventilate"
                and selected.get("interaction_mode") == mode
                and selected.get("snapshot", {}).get("continuous_ms", 0) >= 8_000
                and [a["kind"] for a in actions] == expected
                and all(a["result"] == "ok" for a in actions)
            )
            print("RESULT", json.dumps({"action": selected.get("action"), "variant": selected.get("variant"),
                  "actions": [{k: a.get(k) for k in ("kind", "result", "error")} for a in actions],
                  "suppressed_outputs": selected.get("suppressed_outputs"), "passed": report["passed"]}), flush=True)
        else:
            snapshot = request(base, "/state")
            report["passed"] = (args.scenario == "engaged" and snapshot["state"]["state"] == "engaged"
                                and not any(d.get("emitted") for d in decisions))
            report["result"] = "No automatic physical reminder emitted"
            print(report["result"], flush=True)
        report["elapsed_seconds"] = round(time.monotonic() - started, 2)
    except Exception as error:
        report["passed"] = False
        report["error"] = type(error).__name__
        raise
    finally:
        if session_id:
            try:
                if request(base, "/state")["session_id"] == session_id:
                    request(base, "/sessions/stop", {})
            finally:
                path = Path("data/local") / f"rehearsal-{mode}-{time.time_ns()}.json"
                path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
                print("Report:", path, flush=True)
    return report.get("passed", False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    run = commands.add_parser("run")
    run.add_argument("--mode", required=True, choices=("focus", "buddy"))
    run.add_argument("--environment", choices=("real", "simulated"), default="real")
    run.add_argument("--co2-ppm", type=float, default=1200.0)
    run.add_argument("--scenario", choices=("pause", "engaged"), default="pause")
    run.add_argument("--seconds", type=int, default=80)
    args = parser.parse_args()
    if args.command == "run" and (not 0 <= args.co2_ppm <= 40000 or not 10 <= args.seconds <= 180):
        parser.error("CO2 must be 0..40000 ppm; duration must be 10..180 seconds")
    if args.command == "serve":
        serve(args)
    elif not run_round(args):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
