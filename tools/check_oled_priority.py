"""Check the physical board's display arbitration without motor/audio actions."""

from pathlib import Path
import json
import time
import uuid
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

from studymate.agent.device_find import local_config


def main():
    config = local_config()
    base = config["main_url"].rstrip("/")
    opener = build_opener(ProxyHandler({}))
    report = {"checks": {}, "network_retries": 0}

    def get(path):
        for attempt in range(3):
            try:
                with opener.open(base + path, timeout=8) as response:
                    return json.load(response)
            except HTTPError:
                raise
            except OSError:
                if attempt == 2:
                    raise
                report["network_retries"] += 1
                time.sleep(.3)

    def post(label, params):
        action_id = "priority-proof-" + uuid.uuid4().hex
        payload = {"id": action_id, "kind": "display", "params": params, "expires_ms": 30000}
        req = Request(base + "/action", data=json.dumps(payload, separators=(",", ":")).encode(), headers={
            "Content-Type": "application/json", "X-StudyMate-Token": config["main_action_token"],
        })
        for attempt in range(3):
            try:
                with opener.open(req, timeout=8) as response:
                    result = json.load(response)
                break
            except OSError:
                # Check the original ID before retrying the identical request.
                # Firmware deduplicates IDs; a retry never restarts a display.
                try:
                    result = get("/action/" + action_id)
                    break
                except HTTPError as error:
                    if error.code != 404 or attempt == 2:
                        raise
                report["network_retries"] += 1
        report[label] = result
        print(label, result["result"], result.get("reason"), flush=True)
        return result

    def wait_owner(owner, seconds):
        deadline = time.monotonic() + seconds
        while True:
            status = get("/status")
            if status["display_owner"] == owner or time.monotonic() >= deadline:
                return status
            time.sleep(.5)

    try:
        first = get("/reading")
        report["reading_before"] = first
        assert post("ai_face", {"source": "perception", "expression": "happy", "hold_s": 1})["result"] in ("accepted", "done")
        time.sleep(1.5)
        status = get("/status")
        report["checks"]["face_survives_animation"] = status["display_owner"] == "perception" and status["perception_display_active"]
        assert report["checks"]["face_survives_animation"]
        assert post("reminder", {"lines": ["Priority test", "Reminder first"], "hold_s": 8})["result"] == "done"
        pending = post("ai_during_reminder", {"source": "perception", "expression": "focus", "hold_s": 1})
        report["checks"]["reminder_preempts_ai"] = pending["result"] == "busy" and pending.get("reason") == "display_priority"
        assert report["checks"]["reminder_preempts_ai"]
        status = wait_owner("perception", 14)
        report["checks"]["ai_resumes_after_reminder"] = status["display_owner"] == "perception"
        assert report["checks"]["ai_resumes_after_reminder"]
        assert post("listening", {"expression": "listening"})["result"] == "done"
        blocked = post("ai_during_listening", {"source": "perception", "expression": "focus", "hold_s": 1})
        status = get("/status")
        report["checks"]["listening_preempts_ai"] = blocked["result"] == "busy" and status["display_owner"] == "listening"
        assert report["checks"]["listening_preempts_ai"]
        assert post("stop_listening", {"expression": "listening", "hold_s": 0})["result"] == "done"
        assert wait_owner("perception", 2)["display_owner"] == "perception"
        print("Preemption and restoration verified; waiting for lease expiry", flush=True)
        status = wait_owner("environment", 22)
        report["checks"]["lease_expires_to_environment"] = status["display_owner"] == "environment" and not status["perception_display_active"]
        second = get("/reading")
        report["reading_after"] = second
        report["checks"]["environment_keeps_sampling"] = second["status"] == "valid" and second["boot_id"] == first["boot_id"] and second["seq"] > first["seq"]
        report["checks"]["no_device_error"] = status.get("last_error") is None
        report["passed"] = all(report["checks"].values())
        print("Checks:", report["checks"], flush=True)
        print("Sampling sequence:", first["seq"], "->", second["seq"], flush=True)
    except Exception as error:
        report["passed"] = False
        report["error"] = type(error).__name__
        raise
    finally:
        path = Path("data/local/display-priority-board-test.json")
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print("Report:", path, flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
