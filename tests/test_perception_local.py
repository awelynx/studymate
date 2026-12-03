import hashlib
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
from queue import Queue
import subprocess
import time
from types import SimpleNamespace

import pytest

from perception import computer_activity, download_models
from perception.interface import STATE_PATH_ENV, StatePublisher
from studymate.agent import cli
from studymate.agent.events import PERCEPTION
from studymate.agent.storage import Store


INVALID_COMPUTER_SIGNAL = {
    "computer_signal_valid": False, "idle_seconds": None, "recent_input": None,
}


def test_mac_idle_time_is_cached_and_uses_existing_threshold(monkeypatch):
    now = 0
    calls = []
    readings = iter((4_500_000_000, 5_000_000_000))

    def read_ioreg(command, **options):
        calls.append(command)
        assert options["timeout"] == 1
        assert options["capture_output"] and options["check"]
        return SimpleNamespace(
            stdout=f'    | "OtherIdleTime" = 99\n    | "HIDIdleTime" = {next(readings)}\n',
        )

    monkeypatch.setattr(computer_activity, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(computer_activity, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(computer_activity.subprocess, "run", read_ioreg)
    monitor = computer_activity.ComputerActivityMonitor()
    assert monitor.snapshot() == {
        "computer_signal_valid": True, "idle_seconds": 4.5, "recent_input": True,
    }
    now = 0.99
    assert monitor.snapshot()["idle_seconds"] == 4.5
    assert calls == [["/usr/sbin/ioreg", "-r", "-c", "IOHIDSystem", "-d", "1"]]
    now = 1
    assert monitor.snapshot() == {
        "computer_signal_valid": True, "idle_seconds": 5.0, "recent_input": False,
    }
    assert len(calls) == 2


@pytest.mark.parametrize("failure", [
    FileNotFoundError("ioreg"),
    subprocess.CalledProcessError(1, "ioreg"),
    subprocess.TimeoutExpired("ioreg", 1),
    '    | "HIDIdleTime" = invalid\n',
])
def test_mac_idle_read_failure_invalidates_cached_reading(monkeypatch, failure):
    now = 0
    calls = 0

    def read_ioreg(*args, **options):
        nonlocal calls
        calls += 1
        if calls == 1:
            return SimpleNamespace(stdout='    | "HIDIdleTime" = 2000000000\n')
        if isinstance(failure, Exception):
            raise failure
        return SimpleNamespace(stdout=failure)

    monkeypatch.setattr(computer_activity, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(computer_activity, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(computer_activity.subprocess, "run", read_ioreg)
    monitor = computer_activity.ComputerActivityMonitor()
    assert monitor.snapshot()["computer_signal_valid"] is True
    now = 1
    assert monitor.snapshot() == INVALID_COMPUTER_SIGNAL
    now = 1.99
    assert monitor.snapshot() == INVALID_COMPUTER_SIGNAL
    assert calls == 2


def test_other_platform_skips_native_input_calls(monkeypatch):
    monkeypatch.setattr(computer_activity, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(computer_activity.ctypes, "windll", None, raising=False)
    monkeypatch.setattr(computer_activity.subprocess, "run", lambda *_: pytest.fail("unexpected subprocess"))
    assert computer_activity.ComputerActivityMonitor().snapshot() == INVALID_COMPUTER_SIGNAL


def test_windows_idle_time_still_uses_wrapping_ticks(monkeypatch):
    def last_input(info_pointer):
        info_pointer._obj.dwTime = 0xFFFFFFFF - 499
        return True

    monkeypatch.setattr(computer_activity, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(computer_activity.ctypes, "windll", SimpleNamespace(
        user32=SimpleNamespace(GetLastInputInfo=last_input),
        kernel32=SimpleNamespace(GetTickCount=lambda: 4500),
    ), raising=False)
    assert computer_activity.ComputerActivityMonitor().snapshot() == {
        "computer_signal_valid": True, "idle_seconds": 5.0, "recent_input": False,
    }


def test_state_path_precedence_and_atomic_publish(tmp_path, monkeypatch):
    monkeypatch.delenv(STATE_PATH_ENV, raising=False)
    assert StatePublisher().path == Path(__file__).resolve().parents[1] / "perception/state.json"

    env_path = tmp_path / "environment.json"
    cli_path = tmp_path / "explicit.tmp"
    monkeypatch.setenv(STATE_PATH_ENV, str(env_path))
    assert StatePublisher().path == env_path
    assert StatePublisher().publish({"selected": "environment"})
    publisher = StatePublisher(cli_path)
    assert publisher.path == cli_path
    assert publisher.publish({"selected": "argument"})
    assert json.loads(cli_path.read_text()) == {"selected": "argument"}
    assert json.loads(env_path.read_text()) == {"selected": "environment"}
    assert set(tmp_path.iterdir()) == {cli_path, env_path}


def test_failed_snapshot_replace_keeps_previous_file(tmp_path, monkeypatch):
    from perception import interface

    destination = tmp_path / "state.json"
    publisher = StatePublisher(destination)
    assert publisher.publish({"version": 1})

    def fail_replace(_source, _destination):
        raise PermissionError("synthetic replace failure")

    monkeypatch.setattr(interface.os, "replace", fail_replace)
    assert not publisher.publish({"version": 2})
    assert json.loads(destination.read_text()) == {"version": 1}
    assert list(tmp_path.iterdir()) == [destination]


def test_model_download_checks_size_hash_and_reuses_verified_asset(tmp_path, monkeypatch):
    payload = b"mock model bytes"
    model = download_models.Model(
        "fake.task", download_models.MODELS[0].url, len(payload), hashlib.sha256(payload).hexdigest(),
    )
    replies = iter((payload[:-1], payload + b"X", b"Z" + payload[1:], payload))
    calls = []

    def read_model(url, *, timeout):
        calls.append(url)
        return BytesIO(next(replies))

    monkeypatch.setattr(download_models.OPENER, "open", read_model)
    for error in ("expected", "exceeds", "SHA-256"):
        with pytest.raises(ValueError, match=error):
            download_models.download_model(tmp_path, model)
        assert not list(tmp_path.iterdir())

    download_models.download_model(tmp_path, model)
    download_models.download_model(tmp_path, model)
    assert (tmp_path / model.name).read_bytes() == payload
    assert calls == [model.url] * 4


@pytest.fixture
def preview_module():
    pytest.importorskip("cv2")
    from perception import local_preview

    return local_preview


def request_status(server, method, path, *, headers=None):
    connection = HTTPConnection(*server.server_address, timeout=2)
    try:
        connection.request(method, path, headers=headers or {})
        with connection.getresponse() as response:
            return response.status
    finally:
        connection.close()


def test_preview_binds_loopback_and_encodes_only_for_viewers(preview_module, monkeypatch, capsys):
    np = pytest.importorskip("numpy")
    server = preview_module.LocalPerceptionServer(0, preview=True)
    server.start()
    connection = HTTPConnection(*server.server_address, timeout=2)
    frame = np.full((24, 24, 3), 64, dtype=np.uint8)
    encode = preview_module.cv2.imencode
    calls = []

    def encode_frame(extension, image):
        calls.append((extension, image))
        return encode(extension, image)

    monkeypatch.setattr(preview_module.cv2, "imencode", encode_frame)
    try:
        assert server.server_address[0] == "127.0.0.1"
        assert request_status(server, "POST", "/control/enroll") == 404
        assert request_status(server, "GET", "/preview/status?nonce=1&path=/preview.mjpg") == 200
        assert request_status(server, "GET", "/preview.mjpg?dashboard_retry=3", headers={"Host": "other.test"}) == 403
        assert request_status(server, "GET", "/unknown?path=/preview.mjpg") == 404
        server.publish_frame(frame)
        assert not calls

        connection.request("GET", "/preview.mjpg?dashboard_retry=3")
        with connection.getresponse() as response:
            assert response.status == 200
            assert response.getheader("Cache-Control") == "no-store"
            assert response.getheader("Content-Type") == "multipart/x-mixed-replace; boundary=frame"
            server.publish_frame(frame)
            assert response.readline() == b"--frame\r\n"
            assert response.readline() == b"Content-Type: image/jpeg\r\n"
            size = int(response.readline().split(b":")[1])
            assert response.readline() == b"\r\n"
            jpeg = response.read(size)
            decoded = preview_module.cv2.imdecode(np.frombuffer(jpeg, np.uint8), 1)
            assert np.array_equal(decoded, frame)
        connection.close()

        deadline = time.monotonic() + 2
        while server.has_viewers and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not server.has_viewers
        server.publish_frame(frame)
        assert len(calls) == 1
        assert calls[0][0] == ".jpg" and calls[0][1] is frame
    finally:
        connection.close()
        server.close()
    assert capsys.readouterr() == ("", "")


def test_control_rejects_cross_origin_and_queues_same_origin(preview_module):
    commands = Queue()
    server = preview_module.LocalPerceptionServer(0, preview=False, commands=commands)
    server.start()
    try:
        assert request_status(server, "GET", "/preview.mjpg") == 404
        assert request_status(server, "GET", "/control/enroll") == 404
        assert request_status(server, "POST", "/control/evaluation/7") == 404
        assert request_status(server, "POST", "/control/enroll?ignored", headers={"Host": "other.test"}) == 403
        assert request_status(server, "POST", "/control/enroll?ignored", headers={"Origin": "http://other.test"}) == 403
        assert request_status(server, "POST", "/control/enroll?ignored", headers={"Sec-Fetch-Site": "cross-site"}) == 403
        assert commands.empty()
        headers = {"Origin": f"http://{server.authority}", "Sec-Fetch-Site": "same-origin"}
        for path, key in [
            ("/control/enroll", "e"), ("/control/reset", "r"),
            ("/control/evaluation/stop", "0"),
            *((f"/control/evaluation/{key}", key) for key in "123456"),
        ]:
            assert request_status(server, "POST", f"{path}?ignored=value", headers=headers) == 202
            assert commands.get_nowait() == ord(key)
        assert commands.empty()
    finally:
        server.close()


@pytest.fixture
def fake_tracker(tmp_path, monkeypatch, preview_module):
    np = pytest.importorskip("numpy")
    pytest.importorskip("mediapipe")
    from perception import tracker

    events = []
    server = None
    frames = iter(())
    frame = np.random.default_rng(0).integers(0, 256, (480, 640, 3), dtype=np.uint8)

    class FakeCamera:
        def open(self):
            events.append("open")

        def read(self):
            event = next(frames, None)
            if event is None:
                raise KeyboardInterrupt
            event()
            return True, frame.copy()

        def release(self):
            events.append("release")

    class FakeVerifier:
        def __init__(self):
            self.references = []
            self.enrolled = False

        def enroll(self, frame, faces):
            events.append("enroll")
            self.references.append("synthetic")
            self.enrolled = True
            return True

        def enrollment_embedding(self, frame, faces):
            events.append("enroll")
            embedding = np.zeros(128, dtype=np.float32)
            embedding[0] = 1
            return embedding

        def load_embedding(self, embedding):
            self.enrolled = True

        def clear(self):
            events.append("clear")
            self.references.clear()
            self.enrolled = False

        def detect_faces(self, frame):
            return []

        def verify(self, frame, faces):
            return {"status": "not_enrolled", "target_bbox": None}

    class FakeExpression:
        def detect(self, frame, identity):
            return {
                "expression_valid": False, "facial_expression": "unknown", "robot_expression_hint": "neutral",
            }

        def reset(self):
            pass

        def close(self):
            pass

    class Recorder(tracker.EvaluationRecorder):
        def start(self, key):
            events.append(f"start {key}")
            super().start(key)

        def cancel(self):
            events.append("cancel")
            super().cancel()

    def start_server(_port, **kwargs):
        nonlocal server
        server = preview_module.LocalPerceptionServer(0, **kwargs)
        return server

    def run(arguments, frame_events):
        nonlocal frames
        frames = iter(frame_events)
        tracker.main(arguments)

    def post(path):
        def send_on_frame():
            assert request_status(server, "POST", path) == 202

        return send_on_frame

    pose_detector = SimpleNamespace(
        detect=lambda frame: SimpleNamespace(pose_landmarks=[]),
        draw=lambda *_: pytest.fail("unexpected drawing without viewers"),
        close=lambda: None,
    )
    profile = tmp_path / "synthetic-profile.json"
    profile.write_text(json.dumps({
        "calibration_version": 2,
        "stage_details": {
            stage: {"features": {name: {"std": None} for name in tracker.ActivityClassifier.VISUAL_FEATURES}}
            for stage in tracker.ActivityClassifier.STAGES
        },
    }))
    classifier = tracker.ActivityClassifier
    monkeypatch.setattr(tracker, "Camera", lambda **_: FakeCamera())
    monkeypatch.setattr(tracker, "TargetVerifier", FakeVerifier)
    monkeypatch.setattr(tracker, "DEFAULT_ENROLLMENT_PATH", tmp_path / "enrollment.json")
    monkeypatch.setattr(tracker, "VisionDetector", lambda **_: pose_detector)
    monkeypatch.setattr(tracker, "ExpressionDetector", FakeExpression)
    monkeypatch.setattr(tracker, "ActivityClassifier", lambda: classifier(profile_path=profile))
    monkeypatch.setattr(tracker, "EvaluationRecorder", Recorder)
    monkeypatch.setattr(tracker, "LocalPerceptionServer", start_server)
    monkeypatch.setattr(computer_activity, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(
        computer_activity.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(stdout='    | "HIDIdleTime" = 2000000000\n'),
    )
    for gui in ("imshow", "waitKey", "destroyAllWindows"):
        monkeypatch.setattr(tracker.cv2, gui, lambda *args: pytest.fail("unexpected GUI call"))
    return SimpleNamespace(
        run=run, post=post, events=events, tracker=tracker, pose_detector=pose_detector,
        server=lambda: server,
    )


def test_headless_controls_execute_in_the_tracker(fake_tracker, tmp_path):
    actions = [
        "/control/evaluation/1", "/control/enroll", "/control/evaluation/2",
        "/control/evaluation/stop", "/control/reset", "/control/evaluation/3",
    ]
    fake_tracker.run(
        ["--no-window", "--control-port", "8765", "--state-path", str(tmp_path / "state.json")],
        map(fake_tracker.post, actions),
    )
    assert fake_tracker.events == [
        "cancel", "open", "enroll", "cancel", "start 2", "cancel", "clear", "cancel", "clear", "release",
    ]


def test_tracker_snapshot_is_consumed_by_agent_cli(fake_tracker, tmp_path, monkeypatch):
    snapshot = tmp_path / "state.json"
    env_path = tmp_path / "unused.json"
    monkeypatch.setenv(STATE_PATH_ENV, str(env_path))
    example_path = Path(__file__).resolve().parents[1] / "examples/camera-board-perception-snapshot.json"
    example = json.loads(example_path.read_text())
    source_fields = {
        "source_id": "camera:0", "source_kind": "camera", "calibration_source_mismatch": None, "calibration": "ready",
    }
    database = tmp_path / "agent.db"
    accepted = []

    def stop_polling(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "time", SimpleNamespace(sleep=stop_polling))

    def read_live_snapshot():
        state = json.loads(snapshot.read_text())
        assert state.keys() == example.keys() | source_fields.keys()
        assert {key: state[key] for key in source_fields} == source_fields
        assert state["online"] is True
        assert state["reason"] == "target_not_verified"
        assert cli.main(["--db", str(database), "run", "--perception-file", str(snapshot)]) == 0
        accepted.append(state)

    fake_tracker.run(
        ["--no-window", "--preview-port", "8765", "--state-path", str(snapshot)],
        [lambda: None, read_live_snapshot],
    )
    stopped = json.loads(snapshot.read_text())
    assert stopped.keys() == example.keys() | source_fields.keys()
    assert {key: stopped[key] for key in source_fields} == source_fields
    assert stopped["online"] is False
    assert stopped["reason"] == "session_ended"
    assert not env_path.exists()

    with Store(database) as store:
        row, = store.db.execute("SELECT type, payload FROM events")
        assert row["type"] == PERCEPTION
        assert json.loads(row["payload"])["snapshot"] == accepted[0]


def test_preview_and_window_receive_same_annotated_frame(fake_tracker, tmp_path, monkeypatch):
    tracker = fake_tracker.tracker
    cv2 = tracker.cv2
    encoded, shown, labels = [], [], []
    encode, put_text = cv2.imencode, cv2.putText
    connection = None
    response = None

    def open_preview():
        nonlocal connection, response
        connection = HTTPConnection(*fake_tracker.server().server_address, timeout=2)
        connection.request("GET", "/preview.mjpg")
        response = connection.getresponse()
        assert response.status == 200

    def encode_frame(extension, frame):
        encoded.append(frame)
        return encode(extension, frame)

    def annotate(frame, label, *args):
        labels.append(label)
        return put_text(frame, label, *args)

    def draw_skeleton(frame, result):
        frame[450, 500] = (0, 0, 0)

    monkeypatch.setattr(fake_tracker.pose_detector, "draw", draw_skeleton)
    monkeypatch.setattr(tracker.TargetVerifier, "verify", lambda *_: {
        "status": "matched", "target_bbox": [550, 400, 30, 30],
    })
    monkeypatch.setattr(cv2, "imshow", lambda _title, frame: shown.append(frame))
    monkeypatch.setattr(cv2, "waitKey", lambda _: ord("q"))
    monkeypatch.setattr(cv2, "destroyAllWindows", lambda: None)
    monkeypatch.setattr(cv2, "putText", annotate)
    monkeypatch.setattr(cv2, "imencode", encode_frame)
    try:
        fake_tracker.run(
            ["--preview-port", "8765", "--state-path", str(tmp_path / "state.json")],
            [open_preview],
        )
    finally:
        if response is not None:
            response.close()
        if connection is not None:
            connection.close()
    assert len(shown) == len(encoded) == 1
    assert shown[0] is encoded[0]
    assert tuple(encoded[0][450, 500]) == (0, 0, 0)
    assert tuple(encoded[0][400, 550]) == (0, 255, 0)
    assert "Identity: matched" in labels
    assert "1-6: Evaluate  0: Stop" in labels


@pytest.mark.parametrize("args", [
    ["--no-window"],
    ["--control-port", "8765"],
    ["--preview-port", "0"],
    ["--preview-port", "8765", "--control-port", "8766", "--no-window"],
])
def test_cli_rejects_invalid_listener_options(fake_tracker, args):
    with pytest.raises(SystemExit) as error:
        fake_tracker.tracker.parse_args(args)
    assert error.value.code == 2


def test_managed_tracker_keeps_preview_and_identity_without_calibration(fake_tracker, monkeypatch, tmp_path, capsys):
    from perception.managed import PARENT_ENV

    def missing():
        raise FileNotFoundError

    fake_time = [0.0]
    snapshot = tmp_path / "state.json"
    tracker = fake_tracker.tracker
    monkeypatch.setenv(PARENT_ENV, "1")
    monkeypatch.setattr(tracker, "ActivityClassifier", missing)
    monkeypatch.setattr(tracker, "time", SimpleNamespace(
        monotonic=lambda: fake_time[0], perf_counter=lambda: fake_time[0], sleep=lambda _: None,
    ))
    monkeypatch.setattr(tracker.TargetVerifier, "verify", lambda self, *_: {
        "status": "matched" if self.enrolled else "not_enrolled", "target_bbox": None,
    })

    def inspect_and_enroll():
        state = json.loads(snapshot.read_text())
        assert state["online"] and state["activity"] == "unknown" and not state["enrolled"]
        assert state["calibration"] == "missing" and state["reason"] == "needs_calibration"
        assert request_status(fake_tracker.server(), "GET", "/preview/status") == 200
        assert request_status(fake_tracker.server(), "GET", "/control/sources") == 200
        fake_tracker.post("/control/enroll")()

    def advance():
        fake_time[0] = 2.0

    fake_tracker.run(
        ["--no-window", "--preview-port", "8765", "--state-path", str(snapshot), "--no-uncalibrated-fallback"],
        [lambda: None, inspect_and_enroll, advance],
    )
    assert "open" in fake_tracker.events and "enroll" in fake_tracker.events
    assert '"identity_status": "matched"' in capsys.readouterr().out


@pytest.mark.parametrize("missing_calibration", [False, True])
def test_file_tracker_never_reads_host_keyboard_mouse(fake_tracker, monkeypatch, tmp_path, missing_calibration):
    tracker = fake_tracker.tracker
    snapshot = tmp_path / "replay.json"
    monkeypatch.setattr(tracker, "ComputerActivityMonitor", lambda: pytest.fail("host input read during replay"))
    if missing_calibration:
        def missing():
            raise FileNotFoundError

        monkeypatch.setattr(tracker, "ActivityClassifier", missing)

    def file_capture(source, camera_factory):
        assert source.kind == "file"
        capture = camera_factory()
        capture.fps = lambda: 30
        return capture

    monkeypatch.setattr(tracker, "open_input", file_capture)

    def inspect():
        state = json.loads(snapshot.read_text())
        assert state["replay"] and state["source_kind"] == "file"
        assert not state["computer_signal_valid"] and state["recent_input"] is None and state["idle_seconds"] is None
        assert state["calibration"] == ("missing" if missing_calibration else "ready")
        if missing_calibration:
            assert state["activity"] == "unknown" and state["reason"] == "needs_calibration"

    fake_tracker.run(
        ["--no-window", "--control-port", "8765", "--source", "file:fixture.mp4", "--state-path", str(snapshot)],
        [lambda: None, inspect],
    )


def test_tracker_fallback_waits_for_enrollment_and_smooths_between_activities(fake_tracker, monkeypatch, tmp_path):
    from perception import smoothing

    tracker = fake_tracker.tracker
    snapshot = tmp_path / "fallback.json"
    clock = [0.0]
    idle = [1.0]

    def missing():
        raise FileNotFoundError

    monkeypatch.setattr(tracker, "ActivityClassifier", missing)
    monkeypatch.setattr(tracker, "time", SimpleNamespace(
        monotonic=lambda: clock[0], perf_counter=lambda: clock[0], sleep=lambda _: None,
    ))
    monkeypatch.setattr(smoothing, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(tracker.TargetVerifier, "verify", lambda self, *_: {
        "status": "matched" if self.enrolled else "not_enrolled", "target_bbox": None,
    })
    monkeypatch.setattr(tracker, "ComputerActivityMonitor", lambda: SimpleNamespace(snapshot=lambda: {
        "computer_signal_valid": True, "idle_seconds": idle[0], "recent_input": idle[0] < 5,
    }))

    def advance(at, before, current_idle=1):
        def frame():
            state = json.loads(snapshot.read_text())
            assert state["calibration"] == "fallback"
            assert (state["activity"], state["raw_activity"], state["decision_ready"], state["reason"]) == before
            clock[0], idle[0] = at, current_idle
        return frame

    good = "uncalibrated_fallback"
    fake_tracker.run(
        ["--no-window", "--control-port", "8765", "--state-path", str(snapshot), "--uncalibrated-idle-seconds", "6"],
        [
            fake_tracker.post("/control/enroll"),
            advance(1, ("unknown", "unknown", False, "target_not_verified")),
            advance(2, ("unknown", "screen_study", False, good)),
            advance(3, ("screen_study", "screen_study", True, good), current_idle=6),
            advance(5, ("screen_study", "pause", False, good), current_idle=7),
            advance(6, ("screen_study", "pause", False, good), current_idle=8),
            advance(7, ("pause", "pause", True, good), current_idle=8),
        ],
    )


def test_file_absence_uses_verified_target_and_five_seconds_of_empty_view(preview_module, monkeypatch):
    pytest.importorskip("mediapipe")
    from perception import classifier

    now = [0.0]
    monkeypatch.setattr(classifier, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def setup():
        model = classifier.ActivityClassifier.__new__(classifier.ActivityClassifier)
        model.away_seconds = 5.0
        model.reset()
        return model

    def prediction(model, when, *, replay, status="unknown", faces=0, poses=0, camera_ok=True, computer=None):
        now[0] = when
        result = model.classify({}, computer or {}, status, poses, faces, camera_ok, replay=replay)
        return result["activity"]

    replay_model = setup()
    assert prediction(replay_model, 10, replay=True) == "unknown"
    assert prediction(replay_model, 20, replay=True) == "unknown"
    prediction(replay_model, 21, replay=True, status="verified", faces=1, poses=1)
    assert prediction(replay_model, 22, replay=True, camera_ok=False) == "unknown"
    assert prediction(replay_model, 25, replay=True, poses=1) == "unknown"
    assert prediction(replay_model, 26, replay=True) == "unknown"
    assert prediction(replay_model, 30.999, replay=True) == "unknown"
    assert prediction(replay_model, 31, replay=True) == "away"

    camera_model = setup()
    prediction(camera_model, 21, replay=False, status="verified", faces=1, poses=1)
    assert prediction(camera_model, 22, replay=False) == "unknown"
    assert prediction(camera_model, 31, replay=False) == "unknown"
    idle = {"computer_signal_valid": True, "recent_input": False}
    assert prediction(camera_model, 32, replay=False, computer=idle) == "unknown"
    assert prediction(camera_model, 37, replay=False, computer=idle) == "away"


def test_source_control_switch_resets_frame_pipeline_and_retains_enrollment(fake_tracker, tmp_path, monkeypatch):
    from threading import Thread, get_ident

    from perception.classifier import ActivityClassifier

    tracker = fake_tracker.tracker
    thread_id = get_ident()
    traces, results, connections = [], [], []
    for name, cls in {
        "features": tracker.FeatureExtractor, "pose": tracker.TargetPoseTracker,
        "smoother": tracker.ActivitySmoother, "expression": tracker.ExpressionDetector,
        "classifier": ActivityClassifier,
    }.items():
        original = cls.reset

        def traced_reset(self, *, original=original, label=name):
            traces.append((label, get_ident()))
            return original(self)

        monkeypatch.setattr(cls, "reset", traced_reset)

    original_camera = tracker.Camera

    def open_camera(camera_id):
        camera = original_camera()
        original_open = camera.open

        def open_this_camera():
            traces.append((f"open {camera_id}", get_ident()))
            if camera_id == 7:
                assert_switch_state(current="camera:0", target="alternate")
                time.sleep(2.1)  # A valid switch can take longer than the old control deadline.
            original_open()

        camera.open = open_this_camera
        return camera

    monkeypatch.setattr(tracker, "Camera", open_camera)
    snapshot = tmp_path / "state.json"
    config = tmp_path / "sources.toml"
    config.write_text('[[sources]]\nid = "alternate"\nkind = "camera"\nvalue = 7\nlabel = "Alternate"\n')
    original_detect = tracker.TargetVerifier.detect_faces

    def detect_faces(self, frame):
        traces.append((f"enrolled={self.enrolled}", tuple(self.references)))
        return original_detect(self, frame)

    monkeypatch.setattr(tracker.TargetVerifier, "detect_faces", detect_faces)

    def fetch(method, path, payload=None, headers=None):
        with_server = HTTPConnection(*fake_tracker.server().server_address, timeout=6)
        try:
            with_server.request(method, path, json.dumps(payload) if payload is not None else None, headers or {})
            response = with_server.getresponse()
            body = response.read()
            return response.status, json.loads(body) if body else None
        finally:
            with_server.close()

    def assert_switch_state(*, current, target=None):
        status, listing = fetch("GET", "/control/sources?cache_bust=1")
        assert status == 200 and listing["current_id"] == current
        assert any(item["id"] == "alternate" for item in listing["sources"])
        assert (listing["switching"], listing["switching_to"]) == (target is not None, target)

    def enqueue_switch():
        assert_switch_state(current="camera:0")
        assert fetch("POST", "/control/source", {"id": "http:https://example.invalid/live"})[0] == 404
        assert fetch("POST", "/control/source", {"id": "alternate", "value": 7})[0] == 400
        assert fetch("POST", "/control/source", {"id": "alternate"}, {"Origin": "http://example.invalid"})[0] == 403
        thread = Thread(
            target=lambda: results.append(fetch("POST", "/control/source?retry", {"id": "alternate"})), daemon=True,
        )
        connections.append(thread)
        thread.start()
        deadline = time.monotonic() + 1
        while fake_tracker.server().sources.requests.empty() and time.monotonic() < deadline:
            time.sleep(0.001)
        assert not fake_tracker.server().sources.requests.empty()
        assert_switch_state(current="camera:0", target="alternate")

    fake_tracker.run([
        "--no-window", "--control-port", "8765", "--state-path", str(snapshot), "--sources-config", str(config),
    ], [fake_tracker.post("/control/enroll"), enqueue_switch, lambda: assert_switch_state(current="alternate")])
    for thread in connections:
        thread.join(timeout=3)
    assert results == [(200, {"ok": True, "current_id": "alternate", "error": None})]
    start = traces.index(("open 7", thread_id))
    assert traces[start + 1:start + 8] == [
        ("features", thread_id), ("pose", thread_id), ("classifier", thread_id), ("smoother", thread_id),
        ("classifier", thread_id), ("expression", thread_id), ("enrolled=True", ("synthetic",)),
    ]
    assert fake_tracker.events.count("clear") == 1  # Normal shutdown only.
    assert json.loads(snapshot.read_text())["source_id"] == "alternate"


def test_tracker_ignores_short_outage_then_publishes_sustained_outage(fake_tracker, tmp_path, monkeypatch):
    tracker = fake_tracker.tracker
    now = [0.0]
    snapshots, opens = [], []
    snapshot = tmp_path / "state.json"
    original_publish = StatePublisher.publish

    def publish(self, state):
        snapshots.append((now[0], state))
        return original_publish(self, state)

    monkeypatch.setattr(StatePublisher, "publish", publish)
    monkeypatch.setattr(tracker, "time", SimpleNamespace(
        monotonic=lambda: now[0], perf_counter=lambda: now[0],
        sleep=lambda delay: now.__setitem__(0, now[0] + delay),
    ))
    capture_cls = tracker.VideoCapture
    monkeypatch.setattr(tracker, "VideoCapture", lambda *args, **kw: capture_cls(*args, **kw, clock=lambda: now[0]))
    original_camera = tracker.Camera

    def alternating_camera(**kwargs):
        camera = original_camera(**kwargs)
        opens.append(now[0])
        if len(opens) == 1:
            normal_read = camera.read
            good_frames = 0

            def read():
                nonlocal good_frames
                if good_frames == 0 or (good_frames == 1 and now[0] >= 0.6):
                    good_frames += 1
                    return normal_read()
                return False, None

            camera.read = read
        return camera

    monkeypatch.setattr(tracker, "Camera", alternating_camera)

    def after_short_outage():
        assert len(snapshots) == 1
        assert json.loads(snapshot.read_text()) == snapshots[0][1]
        assert opens == [0]

    fake_tracker.run(
        ["--no-window", "--control-port", "8765", "--state-path", str(snapshot)],
        [lambda: None, after_short_outage, lambda: None],
    )
    assert [state["online"] for _, state in snapshots] == [True, False, True, False]
    assert snapshots[1][1]["reason"] == "source_unavailable"
    assert snapshots[-1][1]["reason"] == "session_ended"
    # First successful reopen occurs one second after the sustained outage is declared.
    assert 1.6 <= snapshots[1][0] <= 1.65
    assert snapshots[1][0] + 1 <= opens[1] <= snapshots[1][0] + 1.05


def test_generated_clip_in_tracker_reports_replay_and_eof(fake_tracker, tmp_path, monkeypatch):
    cv2 = fake_tracker.tracker.cv2
    np = pytest.importorskip("numpy")
    clip = tmp_path / "generated.avi"
    writer = cv2.VideoWriter(str(clip), cv2.VideoWriter_fourcc(*"MJPG"), 20, (64, 48))
    assert writer.isOpened()
    try:
        for fill in (60, 120, 180):
            writer.write(np.full((48, 64, 3), fill, dtype=np.uint8))
    finally:
        writer.release()
    snapshot = tmp_path / "state.json"
    config = tmp_path / "sources.toml"
    config.write_text("loop_file = false\n")
    observed, labels = [], []
    original_publish = StatePublisher.publish

    def publish(self, state):
        observed.append(state)
        if state["reason"] == "source_eof":
            raise KeyboardInterrupt
        return original_publish(self, state)

    tracker = fake_tracker.tracker
    monkeypatch.setattr(StatePublisher, "publish", publish)
    monkeypatch.setattr(tracker, "Camera", lambda **_: pytest.fail("opened a camera during file playback"))
    monkeypatch.setattr(fake_tracker.pose_detector, "draw", lambda *_: None)
    monkeypatch.setattr(cv2, "putText", lambda _, label, *args: labels.append(label))
    monkeypatch.setattr(cv2, "imshow", lambda *_: None)
    monkeypatch.setattr(cv2, "waitKey", lambda _: -1)
    monkeypatch.setattr(cv2, "destroyAllWindows", lambda: None)
    try:
        fake_tracker.run(["--source", f"file:{clip}", "--sources-config", str(config), "--state-path", str(snapshot)], [])
    finally:
        clip.unlink()
    assert "Source: generated.avi" in labels and "REPLAY" in labels
    assert [state["online"] for state in observed] == [True, False, False]
    assert [state["reason"] for state in observed[-2:]] == ["source_eof", "session_ended"]
    assert all(state["source_kind"] == "file" and state["replay"] for state in observed)
