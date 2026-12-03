from .events import ENV, PERSON, SESSION

MINUTE = 60_000
START_MS = 1_800_000_000_000


def sample_events():
    scenarios = ("silent", "short_rest", "ventilate", "wrapup")
    for index, scenario in enumerate(scenarios):
        start = START_MS + index * 30 * MINUTE
        prefix = f"simulation-{scenario}"

        def event(kind, offset, source, **fields):
            return {
                "type": kind, "event_id": f"{prefix}-{source}-{offset}", "source": source,
                "ts_ms": start + offset, "data_origin": "simulated", **fields,
            }

        yield event(SESSION, 0, "sm", action="start", goal_minutes=20, goal_category="review")
        pause_at = {"silent": 2, "short_rest": 17, "ventilate": 11, "wrapup": 21}[scenario]
        for offset in range(0, 23 * MINUTE, 10_000):
            if offset % MINUTE == 0:
                co2 = 650 + offset // 1800 if scenario == "ventilate" else 680
                yield event(ENV, offset, "environment_board", co2_ppm=co2, temperature_c=22.5,
                            humidity_pct=45, status="valid")
            if scenario == "silent" and 5 * MINUTE <= offset < 6 * MINUTE:
                continue
            if scenario == "silent" and 3 * MINUTE <= offset < 4 * MINUTE:
                label = "away"
            elif pause_at * MINUTE <= offset < (pause_at + 1) * MINUTE:
                label = "natural_pause"
            else:
                label = "paper_study"
            yield event(PERSON, offset, "camera_board", label=label, probs={label: 0.96}, quality=0.95)
        yield event(SESSION, 23 * MINUTE, "sm", action="stop")
