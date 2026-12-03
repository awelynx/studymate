from http.client import HTTPConnection
import json
from types import SimpleNamespace

import pytest


@pytest.fixture
def sources():
    pytest.importorskip("cv2")
    from perception import video_sources

    return video_sources


def test_camera_catalog_uses_system_profiler_without_opening_devices(sources, monkeypatch):
    monkeypatch.setattr(sources, "sys", SimpleNamespace(platform="darwin"))

    def list_devices(args, **options):
        assert args == ["system_profiler", "SPCameraDataType", "-json"]
        assert options["timeout"] > 0
        return SimpleNamespace(stdout=json.dumps({
            "SPCameraDataType": [{"_name": "Built-in"}, {"_name": "External"}],
        }))

    monkeypatch.setattr(sources.subprocess, "run", list_devices)
    assert [(item.id, item.label) for item in sources.camera_sources()] == [
        ("camera:0", "Built-in（摄像头 0）"), ("camera:1", "External（摄像头 1）"),
    ]

    def fail(args, **options):
        raise sources.subprocess.TimeoutExpired(args, options["timeout"])

    monkeypatch.setattr(sources.subprocess, "run", fail)
    assert [item.id for item in sources.camera_sources()] == ["camera:0"]
    monkeypatch.setattr(sources, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(sources.subprocess, "run", lambda *_: pytest.fail("unexpected enumeration"))
    assert sources.camera_sources()[0].label == "摄像头 0"


def test_registry_sources_redaction_and_calibration(sources, monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "camera_sources", lambda: [sources.camera_source(0)])
    config = tmp_path / "inputs.toml"
    address = "https://user:password@example.invalid:8443/live?token=private#fragment"
    config.write_text(f'''
loop_file = false
[[sources]]
id = "clip"
kind = "file"
value = "demo.avi"
label = "Example clip"
[[sources]]
id = "network"
kind = "http"
value = "{address}"
label = "Stream {address}"
''')
    registry, clip, loop = sources.load_sources(config, "clip")
    assert not loop and clip.value == str(tmp_path / "demo.avi")
    assert clip.snapshot_fields({}) == {
        "source_id": "clip", "source_kind": "file", "replay": True, "calibration_source_mismatch": None,
    }
    assert clip.snapshot_fields({"camera_id": 0})["calibration_source_mismatch"] is True
    assert clip.snapshot_fields({"source_id": "clip"})["calibration_source_mismatch"] is False
    assert registry["camera:0"].snapshot_fields({"camera_id": 0})["calibration_source_mismatch"] is False
    network = registry["network"]
    assert network.value == address
    assert network.public() == {
        "id": "network", "kind": "http", "value": "example.invalid:8443/live",
        "label": "Stream example.invalid:8443/live",
    }
    assert sources.load_sources(config, f"http:{address}")[1].id == "network"
    first = sources.load_sources(None, f"http:{address}")[1]
    reauthenticated = "https://new:new@example.invalid:8443/live?token=changed"
    assert first.id == sources.load_sources(None, f"http:{reauthenticated}")[1].id
    assert sources.load_sources(None, "camera:3")[1].value == 3
    with pytest.raises(ValueError):
        sources.load_sources(None, "http:ftp://example.invalid/stream")
    with pytest.raises(ValueError):
        sources.load_sources(None, "unknown-id")


def test_preview_draws_non_ascii_source_name_when_font_is_available(sources):
    if sources.overlay_font() is None:
        pytest.skip("no CJK font")
    frame = sources.np.zeros((40, 160, 3), dtype=sources.np.uint8)
    sources.draw_source_label(frame, sources.camera_source(0))
    assert sources.np.any(frame[8:25, 60:, 1:] == 255)


def test_native_open_argument_for_each_kind(sources, monkeypatch, tmp_path, capfd):
    path = tmp_path / "placeholder.avi"
    path.touch()
    address = "https://user:password@example.invalid/live?token=secret"
    calls = []

    def open_cv(value, *options):
        calls.append((value, options))
        if value == address:
            sources.os.write(2, address.encode())
        return SimpleNamespace(isOpened=lambda: True, release=lambda: None, set=lambda *_: True)

    monkeypatch.setattr(sources.cv2, "VideoCapture", open_cv)
    registry = [sources.camera_source(7),
                sources.VideoSource("clip", "file", str(path), "Clip"),
                sources.VideoSource("stream", "http", address, "Stream")]
    for source in registry:
        opened = sources.open_input(source)
        opened.open()
        opened.release()
    assert [value for value, _ in calls] == [7, str(path), address]
    assert calls[2][1] == (sources.cv2.CAP_FFMPEG, [
        sources.cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 1000, sources.cv2.CAP_PROP_READ_TIMEOUT_MSEC, 1000,
    ])
    output = capfd.readouterr()
    assert address not in output.err and address not in output.out


class FakeCapture:
    def __init__(self, key, calls, frames, *, fail=False, fps=10):
        self.key = key
        self.calls = calls
        self.frames = frames
        self.fail = fail
        self.frame_rate = fps
        self.index = 0

    def open(self):
        self.calls.append(("open", self.key))
        if self.fail:
            raise RuntimeError("capture failed")

    def read(self):
        self.calls.append(("read", self.key))
        if self.index == len(self.frames):
            return False, None
        frame = self.frames[self.index]
        self.index += 1
        return True, frame

    def release(self):
        self.calls.append(("release", self.key))

    def fps(self):
        return self.frame_rate

    def position(self):
        return self.index

    def seek(self, frame):
        self.calls.append(("seek", frame))
        self.index = frame
        return True


@pytest.mark.parametrize("kind", ["camera", "http"])
def test_failed_live_read_retries_at_1_2_5_5_seconds_then_recovers(sources, kind):
    clock = [0]
    attempts = []
    target = sources.VideoSource("live", kind, 0 if kind == "camera" else "http://example.invalid", "Live")

    def factory(source):
        attempts.append(clock[0])
        return FakeCapture(source.id, [], [object()] if clock[0] == 14 else [], fail=clock[0] in (2, 9))

    video = sources.VideoCapture(target, loop_file=True, factory=factory, clock=lambda: clock[0])
    video.open()
    for now in (0, 0.99):
        clock[0] = now
        assert video.read() is None and video.offline_reason is None
        assert video.capture is not None and video.retry_at is None
    for now in (1, 1.99, 2, 3.99, 4, 8.99, 9, 13.99):
        clock[0] = now
        assert video.read() is None
        assert video.offline_reason == "source_unavailable"
    clock[0] = 14
    assert video.read() is not None and video.offline_reason is None and video.needs_reset
    assert attempts == [0, 2, 4, 9, 14]
    assert video.read() is None and video.retry_at is None
    clock[0] = 15
    assert video.read() is None and video.retry_at == 16


def test_slow_failed_http_read_uses_elapsed_time(sources):
    clock = [0]

    def failed_read():
        clock[0] += 1
        return False, None

    target = sources.VideoSource("live", "http", "http://example.invalid", "Live")
    capture = FakeCapture(target.id, [], [])
    capture.read = failed_read
    video = sources.VideoCapture(target, loop_file=True, factory=lambda _: capture, clock=lambda: clock[0])
    video.open()
    assert video.read() is None and video.offline_reason == "source_unavailable"
    assert video.retry_at == 2


@pytest.mark.parametrize("loop", [True, False])
@pytest.mark.parametrize("fps", [10, 0])
def test_files_use_fps_or_30_and_loop_or_stay_offline(sources, loop, fps):
    clock, calls = [0], []
    clip = sources.VideoSource("clip", "file", "unused.avi", "Clip")
    video = sources.VideoCapture(
        clip, loop_file=loop, clock=lambda: clock[0],
        factory=lambda source: FakeCapture(source.id, calls, [1, 2], fps=fps),
    )
    video.open()
    interval = 1 / (fps or 30)
    assert video.read() == 1
    clock[0] = interval / 2
    assert video.read() is None and video.offline_reason is None
    assert calls == [("open", "clip"), ("read", "clip")]
    clock[0] = interval
    assert video.read() == 2
    clock[0] = interval * 2
    assert video.read() is None
    if loop:
        assert calls[-1] == ("seek", 0)
        assert video.needs_reset and video.read() == 1
    else:
        assert video.offline_reason == "source_eof" and video.read() is None
        assert calls[-1] == ("release", "clip")


def test_failed_switch_restores_old_file_position_then_success_resets(sources):
    calls = []
    clip = sources.VideoSource("clip", "file", "unused.avi", "Clip")
    broken = sources.VideoSource("broken", "http", "https://example.invalid", "Broken")
    camera = sources.camera_source(0)
    video = sources.VideoCapture(
        clip, loop_file=True, clock=lambda: 0,
        factory=lambda source: FakeCapture(source.id, calls, [1, 2], fail=source == broken),
    )
    video.open()
    assert video.read() == 1
    assert video.switch(broken) == "source_open_failed" and video.source == clip
    assert not video.needs_reset and video.read() == 2
    assert calls[2:7] == [
        ("release", "clip"), ("open", "broken"), ("release", "broken"), ("open", "clip"), ("seek", 1),
    ]
    assert video.switch(camera) is None and video.source == camera and video.needs_reset
    assert calls[-2:] == [("release", "clip"), ("open", "camera:0")]


def test_switching_state_survives_timeout_until_frame_failure(sources):
    from concurrent.futures import ThreadPoolExecutor
    import time

    current, target, other = [sources.camera_source(i) for i in range(3)]
    video = SimpleNamespace(source=current, needs_reset=False)
    controls = sources.SourceControls({source.id: source for source in (current, target, other)}, video)

    with ThreadPoolExecutor() as executor:
        deadline = time.monotonic() + 2
        timed_out = executor.submit(controls.request, target.id, timeout=0.5)
        while controls.requests.empty() and time.monotonic() < deadline:
            time.sleep(0.001)
        assert controls.listing()["switching_to"] == target.id

        def fail_switch(selected):
            assert selected == target
            # Keep the active switch visible after the caller stops waiting.
            assert timed_out.result(timeout=2)["error"] == "switch_timeout"
            assert controls.listing()["switching_to"] == target.id
            assert controls.request(other.id, timeout=0.01)["error"] == "switch_timeout"
            return "source_open_failed"

        video.switch = fail_switch
        assert controls.process(lambda: pytest.fail("unexpected reset"))

    listing = controls.listing()
    assert listing["current_id"] == current.id
    assert listing["switching"] is False and listing["switching_to"] is None
    assert not controls.process(lambda: pytest.fail("cancelled request reached the frame thread"))
