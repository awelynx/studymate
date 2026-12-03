import argparse
from contextlib import nullcontext
import os
from pathlib import Path
import select
import sqlite3
import sys
import time

from .clock import unix_ms
from .config import STATES, load_config
from .decision_model import DEFAULT_MODEL_DIR, MODEL_VERSION
from .events import PERCEPTION_SOURCE
from .jsonl import Follower, PerceptionFile, read_events
from .probe_options import ACTIVITIES, ENERGIES, QUESTIONS, SUITABILITIES
from .runtime import Agent
from .simulate import sample_events
from .storage import Store, encode


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="sm")
    root.add_argument("--db", type=Path, help="SQLite path (or STUDYMATE_DB)")
    root.add_argument("--config", type=Path, help="optional TOML configuration (or STUDYMATE_CONFIG)")
    commands = root.add_subparsers(dest="command", required=True)
    session = commands.add_parser("session").add_subparsers(dest="session_action", required=True)
    start = session.add_parser("start")
    start.add_argument("--goal", type=float, required=True, metavar="MINUTES")
    start.add_argument("--category")
    start.add_argument("--note")
    start.add_argument("--data-origin", choices=("real", "simulated"), default="real")
    for action in ("pause", "resume", "break", "stop"):
        session.add_parser(action)

    runner = commands.add_parser("run")
    runner.add_argument("--mode", choices=("baseline", "live"), default="baseline",
                        help="scoring currently runs only in baseline")
    runner.add_argument("--input", action="append", type=Path, default=[], metavar="JSONL")
    runner.add_argument("--perception-file", type=Path, metavar="JSON")
    runner.add_argument("--poll-seconds", type=float, default=1, help="input polling interval (default: 1)")
    commands.add_parser("labels", help="list unmapped perception activity values in the database")

    feedback = commands.add_parser("feedback").add_subparsers(dest="feedback_kind", required=True)
    suggestion = feedback.add_parser("suggestion")
    suggestion.add_argument("decision_id")
    suggestion.add_argument("response", choices=("accept", "wait"))
    state = feedback.add_parser("state")
    state.add_argument("correct_state", choices=STATES)
    probe = feedback.add_parser("probe")
    probe.add_argument("probe_id")
    probe.add_argument("--activity", choices=ACTIVITIES)
    probe.add_argument("--energy", choices=ENERGIES)
    probe.add_argument("--suitable", choices=SUITABILITIES)
    probe.add_argument("--skip", action="store_true")

    replay = commands.add_parser("replay")
    replay.add_argument("jsonl", type=Path)
    replay.add_argument("--decision-model", action="store_true", help="use the service decision path for replay")
    simulate = commands.add_parser("simulate")
    simulate.add_argument("-o", "--output", type=Path, help="write JSONL to this path (default stdout)")

    serve = commands.add_parser("serve", help="run the loopback StudyMate service")
    serve.add_argument("--mode", choices=("baseline", "live"), default="baseline")
    serve.add_argument("--fake", action="store_true", help="force the offline model")
    serve.add_argument("--no-perception", action="store_true", help="disable managed perception and personal input")
    devices = commands.add_parser("devices", help="work with local StudyMate boards")
    devices.add_subparsers(dest="device_action", required=True).add_parser("find", help="read board addresses over USB")
    voice = commands.add_parser("voice", help="prepare offline spoken reminders")
    voice_commands = voice.add_subparsers(dest="voice_action", required=True)
    voice_build = voice_commands.add_parser("build")
    voice_build.add_argument("--service-config", type=Path)
    voice_build.add_argument("--provider", choices=("voicestudio", "openai", "kokoro"))
    voice_test = voice_commands.add_parser("selftest", help="play two audible test clips and measure local recognition")
    voice_test.add_argument("--volume", type=float, default=0.15)
    voice_test.add_argument("--service-config", type=Path)
    voice_test.add_argument("--port", type=int)
    for verb in ("start", "stop", "talk"):
        command = voice_commands.add_parser(verb)
        command.add_argument("--service-config", type=Path)
        command.add_argument("--port", type=int)
        if verb == "stop":
            command.add_argument("voice_turn_id", nargs="?")
    chat = commands.add_parser("chat", help="chat through the local HTTP service")
    export = commands.add_parser("export", help="export standard session records as JSON")
    filter_by = export.add_mutually_exclusive_group(required=True)
    filter_by.add_argument("--day", metavar="YYYY-MM-DD")
    filter_by.add_argument("--session-id")
    export.add_argument("-o", "--output", type=Path)
    recompute = commands.add_parser("recompute", help="recompute a session record from stored events")
    recompute.add_argument("session_id")
    rebuild = commands.add_parser("rebuild-profile", help="rebuild the profile from remaining evidence")
    perception = commands.add_parser("perception", help="manage the local perception enrollment")
    clear_enrollment = perception.add_subparsers(dest="perception_action", required=True).add_parser(
        "clear", help="clear the saved enrollment through the running service",
    )
    model_commands = commands.add_parser("model").add_subparsers(dest="model_action", required=True)
    train = model_commands.add_parser("train")
    train.add_argument("--data", type=Path, default=Path("data/vignettes-v2"))
    train.add_argument("--selection", type=Path, default=Path("experiments/route-compare-v2/results/selection.json"))
    train.add_argument("--output", type=Path, default=DEFAULT_MODEL_DIR)
    train.add_argument("--version", default=MODEL_VERSION, help=f"version for the trained model (default: {MODEL_VERSION})")
    rollback = model_commands.add_parser("rollback", help="activate an existing version through the running service")
    rollback.add_argument("version")
    rollback.add_argument("--port", type=int, required=True)
    for command in (serve, chat, export, recompute, rebuild, clear_enrollment):
        command.add_argument("--port", type=int)
        command.add_argument("--service-config", type=Path)
    return root


def warn(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


class TerminalProbes:
    def __init__(self):
        self.probe_id = None
        self.buffer = b""
        try:
            self.stdin = sys.stdin.fileno()
        except (AttributeError, OSError, ValueError):
            self.stdin = None

    def prompt(self, probe_id: str) -> None:
        self.probe_id = probe_id
        lines = [f"提示前自评 {probe_id}"]
        for ordinal, (question, options) in enumerate(QUESTIONS, start=1):
            choices = "、".join(f"{index} {label}" for index, label in enumerate(options.values(), start=1))
            lines.append(f"{ordinal}. {question} {choices}、skip 跳过")
        lines.append("按顺序输入三项，例如「1 skip 3」。输入「skip」跳过整次自评。")
        print("\n".join(lines), flush=True)

    def poll(self, store: Store, now: int) -> None:
        probe_id = self.probe_id
        if probe_id is None or self.stdin is None:
            return
        if b"\n" not in self.buffer:
            if not select.select([self.stdin], [], [], 0)[0]:
                return
            chunk = os.read(self.stdin, 4096)
            if not chunk:
                self.stdin = None
                return
            self.buffer += chunk
        line, separator, self.buffer = self.buffer.partition(b"\n")
        if not separator:
            self.buffer = line
            return
        try:
            parts = line.decode().split()
            if parts == ["skip"]:
                store.answer_probe(probe_id, now)
            else:
                if len(parts) != len(QUESTIONS):
                    raise ValueError("请输入三项，例如「1 skip 3」，或输入「skip」")
                answers = []
                for part, (_, options) in zip(parts, QUESTIONS, strict=True):
                    codes = {str(index): value for index, value in enumerate(options, start=1)}
                    if part != "skip" and part not in codes:
                        raise ValueError("请输入各题的选项编号或「skip」")
                    answers.append(codes.get(part))
                activity, energy, suitability = answers
                store.answer_probe(probe_id, now, activity=activity, energy=energy, suitability=suitability)
        except ValueError as error:
            warn(str(error))
        else:
            self.probe_id = None
            self.buffer = b""
            print("提示前自评已记录。", flush=True)


def unmapped_perception_activities(counts: dict[str, int], config) -> dict[str, int]:
    labels = config.perception_sources[PERCEPTION_SOURCE].labels
    return {activity: count for activity, count in counts.items() if activity not in labels}


def run(
    store: Store, config, mode: str, paths: list[Path], poll_seconds: float,
    perception_file: Path | None = None,
) -> None:
    if not 0 < poll_seconds <= 60:
        raise ValueError("poll-seconds must be positive and at most 60")
    agent = Agent(store, config, mode=mode)
    followers = [Follower(path) for path in paths]
    perception = PerceptionFile(perception_file) if perception_file is not None else None
    start_seq = store.db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
    terminal = TerminalProbes()
    pending = store.db.execute(
        "SELECT probe_id FROM probes WHERE status='prompted' ORDER BY prompted_ms DESC LIMIT 1"
    ).fetchone()
    if pending:
        terminal.probe_id = pending["probe_id"]
    try:
        while True:
            for follower in followers:
                follower.poll(store, warn)
            if perception is not None:
                perception.poll(store, warn)
            now = agent.clock()
            tick = agent.tick(now)
            terminal.poll(store, now)
            for probe_id in tick.probes:
                terminal.prompt(probe_id)
            time.sleep(poll_seconds)
    finally:
        counts = store.perception_activity_counts(start_seq)
        if counts or perception is not None:
            warn(f"遇到的未映射取值及次数：{encode(unmapped_perception_activities(counts, config))}")
        if perception is not None:
            warn(f"感知文件跳过的无效读取次数：{perception.bad_reads}")


def replay(
    store: Store, config, path: Path, *, use_decision_model: bool = False,
) -> None:
    events = list(read_events(path))
    if not events:
        raise ValueError("replay file has no events")
    if use_decision_model:
        from .model import FakeProvider
        from .service import StudyService
        from .service_types import ServiceSettings

        settings = ServiceSettings(personal_source="http", environment_source="http")
        end_ms = max(event["ts_ms"] for event in events)
        store.clock = lambda: end_ms
        service = StudyService(store, settings, FakeProvider(), config=config)
        agent = service.agent
        agent.replay = True
    else:
        agent = Agent(store, config, replay=True)
    with store.transaction():
        cursor = agent.stored_cursor()
        for event in events:
            inserted = store.ingest(event, received_ms=event["ts_ms"], warn=warn)
            if inserted and event["ts_ms"] <= cursor:
                raise ValueError("replay would add events before the existing timeline; use a fresh replay database")
    agent.tick(max(event["ts_ms"] for event in events))


def record_feedback(store: Store, args, now: int) -> None:
    if args.feedback_kind == "suggestion":
        print(store.add_feedback(args.response, now, decision_id=args.decision_id))
    elif args.feedback_kind == "state":
        print(store.add_feedback("state", now, correct_state=args.correct_state))
    else:
        answered = any(value is not None for value in (args.activity, args.energy, args.suitable))
        if answered == args.skip:
            raise ValueError("请填写至少一题，或用 --skip 跳过整次自评")
        store.answer_probe(
            args.probe_id, now, activity=args.activity, energy=args.energy, suitability=args.suitable,
        )
        print("提示前自评已记录。")


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "voice":
            from .service import load_service_settings
            path = args.service_config or os.environ.get("STUDYMATE_SERVICE_CONFIG")
            if args.voice_action != "build":
                from .service_cli import voice_command

                settings = load_service_settings(path, port=args.port)
                return voice_command(settings.port, args)
            from .voice_cache import build

            settings = load_service_settings(path)
            for clip in build(settings, provider=args.provider):
                fields = ("text", "duration_s", "synthesis_s", "reused", "estimated_usd")
                print(encode({key: clip[key] for key in fields if key in clip}))
            return 0
        if args.command == "devices":
            from .device_find import LOCAL_DEVICES, find_devices

            found, unavailable = find_devices()
            for device, label in (("main", "主板"), ("camera", "摄像头板")):
                if f"{device}_url" in found:
                    print(f"{label}地址已保存到 {LOCAL_DEVICES}")
                elif device in unavailable:
                    warn(f"{label}没有可用地址，请确认已联网后重试")
                else:
                    warn(f"无法从 USB 读取{label}，请确认已连接、串口空闲且已部署固件")
            return 0 if found else 1
        if args.command == "model":
            if args.model_action == "rollback":
                from .service_cli import rollback_adapter

                rollback_adapter(args.port, args.version)
                return 0
            from .train_model import train

            result = train(args.data, args.selection, args.output, version=args.version)
            print(encode({"version": result["version"], "metrics": result["metrics"]}))
            return 0
        if args.command in {"serve", "chat", "export", "recompute", "rebuild-profile", "perception"}:
            from .service_cli import service_command

            args.config = args.config or os.environ.get("STUDYMATE_CONFIG")
            args.service_config = args.service_config or os.environ.get("STUDYMATE_SERVICE_CONFIG")
            service_command(args)
            return 0
        if args.command == "simulate":
            destination = args.output.open("w", encoding="utf-8") if args.output else nullcontext(sys.stdout)
            with destination as output:
                for event in sample_events():
                    print(encode(event), file=output)
            return 0

        db = args.db
        if args.command == "replay" and db is None and not os.environ.get("STUDYMATE_DB"):
            db = Path("data/local/replay.sqlite3")
        open_store = Store
        if args.command == "replay" and args.decision_model:
            from .service_store import ServiceStore

            open_store = ServiceStore
        with open_store(db) as store:
            if args.command == "session":
                fields = {}
                if args.session_action == "start":
                    fields["goal_minutes"] = args.goal
                    if args.category is not None:
                        fields["goal_category"] = args.category
                    if args.note is not None:
                        fields["note"] = args.note
                print(store.session_command(
                    args.session_action, unix_ms(), fields, getattr(args, "data_origin", "real"),
                ))
            elif args.command == "feedback":
                record_feedback(store, args, unix_ms())
            else:
                config = load_config(args.config or os.environ.get("STUDYMATE_CONFIG"))
                if args.command == "run":
                    run(store, config, args.mode, args.input, args.poll_seconds, args.perception_file)
                elif args.command == "labels":
                    print(encode(unmapped_perception_activities(store.perception_activity_counts(), config)))
                else:
                    replay(store, config, args.jsonl, use_decision_model=args.decision_model)
        return 0
    except KeyboardInterrupt:
        return 0
    except (ValueError, OSError, sqlite3.Error) as error:
        warn(f"sm: {error}")
        return 1
