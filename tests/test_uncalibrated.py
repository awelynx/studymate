import pytest

from perception.uncalibrated import UncalibratedFallback


def prediction(fallback, now=0, *, identity="matched", idle=0, valid=True, faces=1, poses=0, camera_ok=True):
    return fallback.classify(
        now=now, identity=identity, raw_face_count=faces, raw_pose_count=poses, camera_ok=camera_ok,
        computer={"computer_signal_valid": valid, "idle_seconds": idle, "recent_input": idle is not None and idle < 5},
    )


@pytest.mark.parametrize(("idle", "activity"), [(0, "screen_study"), (19.999, "screen_study"), (20, "pause"), (50, "pause")])
def test_confirmed_person_uses_idle_threshold_without_pose(idle, activity):
    assert prediction(UncalibratedFallback(), idle=idle) == {"activity": activity, "reason": "uncalibrated_fallback"}
    assert prediction(UncalibratedFallback(6), idle=6)["activity"] == "pause"


@pytest.mark.parametrize(("overrides", "reason"), [
    ({"identity": "not_enrolled"}, "target_not_verified"),
    ({"identity": "ambiguous"}, "target_not_verified"),
    ({"identity": "unknown"}, "target_not_verified"),
    ({"camera_ok": False}, "camera_quality_insufficient"),
    ({"valid": False}, "computer_signal_invalid"),
    ({"idle": None}, "computer_signal_invalid"),
])
def test_uncertain_inputs_remain_unknown(overrides, reason):
    assert prediction(UncalibratedFallback(), **overrides) == {"activity": "unknown", "reason": reason}


@pytest.mark.parametrize("interrupt", [
    {"faces": 1}, {"poses": 1}, {"idle": 0}, {"camera_ok": False}, {"valid": False},
])
def test_away_requires_five_uninterrupted_seconds_of_empty_idle_view(interrupt):
    fallback = UncalibratedFallback()
    empty = {"identity": "unknown", "idle": 6, "faces": 0, "poses": 0}
    assert prediction(fallback, 0, **empty)["activity"] == "unknown"
    assert prediction(fallback, 6, **empty)["activity"] == "unknown"
    prediction(fallback, 7)
    assert prediction(fallback, 8, **empty)["activity"] == "unknown"
    assert prediction(fallback, 12, **(empty | interrupt))["activity"] == "unknown"
    assert prediction(fallback, 13, **empty)["activity"] == "unknown"
    assert prediction(fallback, 17.999, **empty)["activity"] == "unknown"
    assert prediction(fallback, 18, **empty) == {"activity": "away", "reason": "uncalibrated_fallback"}
    fallback.reset()
    assert prediction(fallback, 19, **empty)["activity"] == "unknown"
    assert prediction(fallback, 25, **empty)["activity"] == "unknown"
