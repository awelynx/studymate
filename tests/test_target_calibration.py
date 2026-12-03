import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def calibration(monkeypatch, tmp_path):
    pytest.importorskip("cv2")
    import numpy as np
    from perception import target_calibration, video_sources

    monkeypatch.setattr(video_sources, "camera_sources", lambda: [video_sources.camera_source(0)])
    profile_path = tmp_path / "profile.json"
    monkeypatch.setattr(target_calibration, "PROFILE_PATH", profile_path)

    clips = {
        "full.mp4": [(index / 10, 2 if index == 0 else 1) for index in range(30)],
        "away.mp4": [(index / 10, 0) for index in range(6)],
    }
    captures = []
    enrolled = []
    analysis = []
    cleanup = []

    class Capture:
        def __init__(self, source):
            assert source.kind == "file"
            self.path = Path(source.value)
            assert self.path.parent == tmp_path
            self.frames = iter(enumerate(clips[self.path.name]))

        def open(self):
            captures.append(self.path.name)

        def read(self):
            item = next(self.frames, None)
            if item is None:
                return False, None
            index, (self.timestamp, mode) = item
            frame = np.zeros((160, 160, 3), dtype=np.uint8)
            frame[0, 0, :2] = index, mode
            return True, frame

        def timestamp_seconds(self):
            return self.timestamp

        def fps(self):
            return 10

        def release(self):
            cleanup.append(self.path.name)

    class Verifier:
        def __init__(self):
            self.references = []

        def detect_faces(self, frame):
            return [(25, 10, 120, 90)] * int(frame[0, 0, 1])

        def enroll(self, frame, faces):
            assert len(faces) == 1
            enrolled.append(int(frame[0, 0, 0]))
            self.references.append(object())

        def verify(self, frame, faces):
            assert len(self.references) >= 3
            return (
                {"status": "matched", "target_bbox": faces[0]} if len(faces) == 1
                else {"status": "not_matched", "target_bbox": None}
            )

        def clear(self):
            cleanup.append("verifier")
            self.references.clear()

    class Detector:
        def __init__(self, num_poses):
            assert num_poses == 3

        def detect(self, frame, *, timestamp_ms):
            index, mode = map(int, frame[0, 0, :2])
            analysis.append((timestamp_ms, index))
            if mode == 0:
                return SimpleNamespace(pose_landmarks=[])
            points = [SimpleNamespace(x=.45, y=.3, visibility=1.0) for _ in range(33)]
            points[11].x, points[11].y = .3, .6
            points[12].x, points[12].y = .7, .6
            points[15].x, points[15].y = .32 + .003 * index, .75
            points[16].x, points[16].y = .72 + .003 * index, .75
            return SimpleNamespace(pose_landmarks=[points])

        def close(self):
            cleanup.append("detector")

    monkeypatch.setattr(target_calibration, "open_input", Capture)
    monkeypatch.setattr(target_calibration, "TargetVerifier", Verifier)
    monkeypatch.setattr(target_calibration, "VisionDetector", Detector)
    return SimpleNamespace(
        module=target_calibration, sources=video_sources, profile_path=profile_path, clips=clips,
        captures=captures, enrolled=enrolled, analysis=analysis, cleanup=cleanup,
    )


def make_manifest():
    return {
        "enroll": {"start_s": 0, "end_s": .6},
        "screen_reading": {"start_s": .6, "end_s": 1.2},
        "screen_typing": {"start_s": 1.2, "end_s": 1.8},
        "paper_study": {"start_s": 1.8, "end_s": 2.4},
        "pause": {"start_s": 2.4, "end_s": 3},
        "away": {"start_s": 0, "end_s": .6, "source": "file:away.mp4"},
    }


def invoke(calibration, tmp_path, manifest, *options):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return calibration.module.main(["--manifest", str(path), *options])


def test_manifest_reuses_features_and_quality_gates_without_gui(calibration, monkeypatch, tmp_path):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected UI, wait or host computer signal")

    monkeypatch.setattr(calibration.module, "ComputerActivityMonitor", unexpected)
    for method in ("imshow", "waitKey", "destroyAllWindows", "imwrite"):
        monkeypatch.setattr(calibration.module.cv2, method, unexpected)
    monkeypatch.setattr(calibration.module.time, "sleep", unexpected)

    path = f"file:{tmp_path / 'full.mp4'}"
    assert invoke(calibration, tmp_path, make_manifest(), "--source", path) == 0
    assert calibration.captures == ["full.mp4"] * 5 + ["away.mp4"]
    assert calibration.cleanup == calibration.captures + ["verifier", "detector"]
    assert calibration.enrolled == [1, 2, 3]
    assert [index for _, index in calibration.analysis] == list(range(6, 30)) + list(range(6))
    assert [ms for ms, _ in calibration.analysis] == list(range(0, 3000, 100))
    profile = json.loads(calibration.profile_path.read_text())
    assert profile["calibration_version"] == 2 and profile["camera_id"] is None
    assert profile["source_kind"] == "file" and profile["computer_signal_origin"] == "manifest"
    _, same_source, _ = calibration.sources.load_sources(None, path)
    assert profile["source_id"] == same_source.id
    assert same_source.snapshot_fields(profile)["calibration_source_mismatch"] is False
    assert calibration.sources.camera_source(0).snapshot_fields(profile)["calibration_source_mismatch"] is True
    assert profile["states"]["screen_study"]["sample_count"] == 6
    for label, stage in profile["stage_details"].items():
        assert stage["sample_count"] == 3 and stage["computer_valid_rate"] == 1.0
        active = label == "screen_typing"
        assert stage["features"]["idle_seconds"]["median"] == (0 if active else 5)
        assert stage["features"]["recent_input"]["median"] == int(active)
        if label != "away":
            assert stage["valid_pose_rate"] == stage["verified_rate"] == 1.0
            assert stage["features"]["wrist_motion"]["median"] == pytest.approx(.075)


def test_manifest_ranges_use_frame_timestamps_and_can_each_name_a_file(calibration, tmp_path):
    cal = calibration.module
    manifest = make_manifest()
    for row in manifest.values():
        row.setdefault("source", "file:full.mp4")
    assert invoke(calibration, tmp_path, manifest) == 0

    calibration.clips["full.mp4"] = [(stamp, 1) for stamp in (.0, .03, .32, .39, .68, .72)]
    video = calibration.sources.load_sources(None, f"file:{tmp_path / 'full.mp4'}")[1]
    frames = list(cal.segment_frames(cal.Segment(video, .25, .70)))
    assert [offset for offset, _ in frames] == pytest.approx([.07, .14, .43])
    assert [int(frame[0, 0, 0]) for _, frame in frames] == [2, 3, 4]


@pytest.mark.parametrize(("problem", "expected"), [
    ("enrollment", "enroll: need at least 3 valid single-face samples, obtained 2"),
    ("range", "paper_study: video ended or could not decode through 5 s"),
    ("quality", "paper_study: valid_pose_rate 0.0% is below 60%"),
    ("away", "away: target associated"),
])
def test_failed_manifest_reports_stage_and_preserves_previous_calibration(
    problem, expected, calibration, tmp_path, capsys,
):
    manifest = make_manifest()
    if problem == "enrollment":
        manifest["enroll"]["end_s"] = .3
    elif problem == "range":
        manifest["paper_study"]["end_s"] = 5
    elif problem == "quality":
        calibration.clips["full.mp4"][18:24] = [(index / 10, 0) for index in range(18, 24)]
    else:
        manifest["away"] = {"start_s": .6, "end_s": 1.2}

    calibration.profile_path.write_text("previous calibration")
    assert invoke(calibration, tmp_path, manifest, "--source", f"file:{tmp_path / 'full.mp4'}") == 1
    assert expected in capsys.readouterr().err
    assert calibration.profile_path.read_text() == "previous calibration"
    assert calibration.cleanup == calibration.captures + ["verifier", "detector"]


def test_manifest_format_errors_are_nonzero_before_opening_any_source(calibration, tmp_path, capsys):
    manifest = make_manifest()
    manifest["pause"]["end_s"] = True
    with pytest.raises(SystemExit, match="2"):
        invoke(calibration, tmp_path, manifest, "--source", f"file:{tmp_path / 'full.mp4'}")
    assert "pause: expected finite seconds" in capsys.readouterr().err
    manifest["pause"]["end_s"] = 3
    with pytest.raises(SystemExit, match="2"):
        invoke(calibration, tmp_path, manifest, "--camera", "0")
    assert "enroll: manifest segments require a file source" in capsys.readouterr().err
    assert calibration.captures == []


def test_generated_clip_decodes_only_frames_inside_manifest_range(calibration, monkeypatch, tmp_path):
    import cv2
    import numpy as np

    path = tmp_path / "synthetic.avi"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 10.0, (64, 64))
    try:
        assert writer.isOpened()
        for index in range(10):
            writer.write(np.full((64, 64, 3), 20 * index, dtype=np.uint8))
    finally:
        writer.release()

    cal = calibration.module
    monkeypatch.setattr(cal, "open_input", calibration.sources.open_input)
    source = calibration.sources.load_sources(None, f"file:{path}")[1]
    frames = list(cal.segment_frames(cal.Segment(source, .2, .7)))
    assert [elapsed for elapsed, _ in frames] == pytest.approx([0, .1, .2, .3, .4])
    assert [float(frame.mean()) for _, frame in frames] == pytest.approx([40, 60, 80, 100, 120], abs=2)


def test_interactive_camera_still_uses_host_computer_monitor(calibration, monkeypatch):
    cal = calibration.module
    recording = []
    monitor = SimpleNamespace(snapshot=lambda: {"computer_signal_valid": True})
    capture = SimpleNamespace(open=lambda: None, read=lambda: (True, None), release=lambda: recording.append("release"))

    def open_camera(source):
        assert source.id == "camera:3" and source.value == 3
        return capture

    def stage(read, detector, verifier, tracker, extractor, computer, label, instruction, duration):
        assert read is capture.read and computer is monitor and duration == 10
        recording.append(label)
        return [{**computer.snapshot(), "vision_valid": label != "away",
                 "target_status": "unknown" if label == "away" else "verified", "raw_pose_count": 1}]

    monkeypatch.setattr(cal, "open_input", open_camera)
    monkeypatch.setattr(cal, "ComputerActivityMonitor", lambda: monitor)
    monkeypatch.setattr(cal, "enroll_target", lambda read, _: recording.append("enroll"))
    monkeypatch.setattr(cal, "collect_stage", stage)
    monkeypatch.setattr(cal.cv2, "destroyAllWindows", lambda: recording.append("close window"))
    assert cal.main(["--camera", "3"]) == 0
    assert recording == ["enroll", "screen_reading", "screen_typing", "paper_study", "pause", "away",
                         "release", "close window"]
    profile = json.loads(calibration.profile_path.read_text())
    assert profile["source_id"] == "camera:3" and profile["camera_id"] == 3
    assert "computer_signal_origin" not in profile
