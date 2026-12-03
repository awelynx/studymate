"""Read-only SCD40 breath-response logging with explicit manual phase markers."""

import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import statistics
import time
from urllib.request import build_opener, ProxyHandler

from studymate.agent.device_find import local_config

ACTIVE = Path("data/local/current-co2-recording.txt")
COLUMNS = (
    "phase", "received_utc", "sample_estimated_utc", "rtt_ms", "boot_id", "seq",
    "status", "co2_ppm", "temperature_c", "humidity_pct", "age_ms",
)


def utc(milliseconds=None):
    return datetime.fromtimestamp(time.time() if milliseconds is None else milliseconds / 1000,
                                  timezone.utc).isoformat()


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def mark(args):
    folder = Path(ACTIVE.read_text().strip())
    path = folder / "phases.json"
    markers = json.loads(path.read_text())
    if markers[-1]["phase"] == "done":
        raise ValueError("This recording has already ended")
    markers.append({"phase": args.phase, "ts_ms": time.time_ns() // 1_000_000,
                    "utc": utc(), "operator_note": args.note})
    write_json(path, markers)
    print("Phase:", args.phase, "at", markers[-1]["utc"])


def summarize(folder):
    with (folder / "readings.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    valid = [row for row in rows if row["status"] == "valid" and row["co2_ppm"]]
    baseline = [float(row["co2_ppm"]) for row in valid if row["phase"] == "baseline"]
    after = [float(row["co2_ppm"]) for row in valid if row["phase"] in ("breath", "recovery")]
    result = {
        "experiment": "breath_perturbation_response_not_room_ventilation",
        "valid_samples": len(valid), "invalid_samples": len(rows) - len(valid),
        "counts_by_phase": {phase: sum(r["phase"] == phase for r in valid)
                            for phase in ("baseline", "breath", "recovery", "boundary")},
        "baseline_median_ppm": statistics.median(baseline) if baseline else None,
        "baseline_min_ppm": min(baseline) if baseline else None,
        "baseline_max_ppm": max(baseline) if baseline else None,
        "post_exposure_peak_ppm": max(after) if after else None,
        "last_valid_ppm": float(valid[-1]["co2_ppm"]) if valid else None,
        "interpretation": "Qualitative response check only; no reference-gas calibration or ventilation claim.",
    }
    if baseline and after:
        result["peak_minus_baseline_ppm"] = max(after) - statistics.median(baseline)
    write_json(folder / "summary.json", result)
    return result


def record(args):
    name = datetime.now(timezone.utc).strftime("co2-breath-%Y%m%dT%H%M%SZ")
    folder = (Path("../experiments") / name).resolve()
    folder.mkdir(parents=True)
    phase_file = folder / "phases.json"
    write_json(phase_file, [{"phase": "baseline", "ts_ms": time.time_ns() // 1_000_000,
                             "utc": utc(), "operator_note": "normal breathing; no directed breath at sensor"}])
    ACTIVE.parent.mkdir(parents=True, exist_ok=True)
    ACTIVE.write_text(str(folder) + "\n")
    base = local_config()["main_url"].rstrip("/")
    write_json(folder / "metadata.json", {
        "experiment": "breath_perturbation_response", "data_origin": "real",
        "source": base + "/reading", "started_utc": utc(), "interval_s": 5,
        "timestamp_note": "Sample time estimated using receive time, device age and half RTT; boundary samples excluded.",
        "phase_note": "Operator marks phases; actual breath onset/offset may differ from cue timestamps.",
        "scope": "sensor response only; not room ventilation, CO2 calibration or model evaluation",
    })
    opener = build_opener(ProxyHandler({}))
    deadline, seen, baseline_announced = time.monotonic() + args.max_seconds, set(), False
    print("Recording:", folder, flush=True)
    print("BASELINE: breathe normally, without directing breath at the sensor.", flush=True)
    try:
        with (folder / "readings.csv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=COLUMNS)
            writer.writeheader()
            while time.monotonic() < deadline:
                markers = json.loads(phase_file.read_text())
                if markers[-1]["phase"] == "done":
                    break
                started = time.time_ns() // 1_000_000
                next_poll = time.monotonic() + 5
                try:
                    with opener.open(base + "/reading", timeout=8) as response:
                        value = json.load(response)
                    received = time.time_ns() // 1_000_000
                    identity = (value.get("boot_id"), value.get("seq"))
                    if identity not in seen:
                        seen.add(identity)
                        rtt = received - started
                        estimated = received - value.get("age_ms", 0) - rtt / 2
                        history = json.loads(phase_file.read_text())
                        possible = [m for m in history if m["ts_ms"] <= estimated]
                        phase = possible[-1]["phase"] if possible else "boundary"
                        if any(abs(estimated - m["ts_ms"]) <= rtt / 2 for m in history):
                            phase = "boundary"
                        row = {key: value.get(key, "") for key in COLUMNS}
                        row.update(phase=phase, received_utc=utc(received),
                                   sample_estimated_utc=utc(estimated), rtt_ms=rtt)
                        if value.get("age_ms", 0) > 120_000:
                            row["status"] = "stale"
                        writer.writerow(row)
                        stream.flush()
                        print(phase, value.get("seq"), value.get("co2_ppm"), value.get("status"), flush=True)
                    if not baseline_announced and received - markers[0]["ts_ms"] >= 60_000:
                        print("BASELINE_60_SECONDS_RECORDED", flush=True)
                        baseline_announced = True
                except (OSError, ValueError) as error:
                    writer.writerow({"phase": markers[-1]["phase"], "received_utc": utc(),
                                     "status": "network_" + type(error).__name__})
                    stream.flush()
                time.sleep(max(0, next_poll - time.monotonic()))
    except KeyboardInterrupt:
        print("Recording interrupted by operator", flush=True)
    result = summarize(folder)
    print("Saved summary:", result, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("record")
    run.add_argument("--max-seconds", type=int, default=900)
    marker = sub.add_parser("mark")
    marker.add_argument("phase", choices=("breath", "recovery", "done"))
    marker.add_argument("--note", default="operator cue")
    args = parser.parse_args()
    (record if args.command == "record" else mark)(args)


if __name__ == "__main__":
    main()
