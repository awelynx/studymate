from collections.abc import Iterable
from math import cos, pi

from .events import ENV, PERSON
from .service_types import ServiceSettings
from .simulate import MINUTE, START_MS, sample_events


class Simulator:
    """Play the existing person-signal scenarios against a wall-clock origin."""

    def __init__(
        self, started_ms: int, samples: Iterable[dict] | None = None, *,
        settings: ServiceSettings | None = None, high_co2: float = 1000,
    ):
        self.started_ms = started_ms
        self.settings = settings or ServiceSettings()
        self.co2_swing = self.settings.simulation_co2_swing_ppm
        if self.co2_swing is None:
            self.co2_swing = max(0, high_co2 - self.settings.simulation_co2_base_ppm)
        if self.settings.simulation_humidity_base_pct + self.settings.simulation_humidity_swing_pct > 100:
            raise ValueError("simulated humidity must stay within 0–100%")
        fixtures = tuple(sample_events()) if samples is None else tuple(samples)
        self.samples = tuple(event for event in fixtures if event["type"] == PERSON)
        self.index = 0
        self.cycle = 0
        self.next_environment_ms = started_ms

    def due(self, now: int, *, personal: bool, environment: bool):
        if personal:
            while self.samples:
                sample = self.samples[self.index]
                at = self.started_ms + self.cycle * 120 * MINUTE + sample["ts_ms"] - START_MS
                if at > now:
                    break
                yield {
                    **sample, "source": "simulated_person", "event_id": f"simulated_person:{at}",
                    "ts_ms": at, "data_origin": "simulated",
                }
                self.index += 1
                if self.index == len(self.samples):
                    self.index = 0
                    self.cycle += 1
        if environment:
            while self.next_environment_ms <= now:
                at = self.next_environment_ms
                self.next_environment_ms += round(self.settings.simulation_environment_interval_seconds * 1000)
                period = self.settings.simulation_environment_period_minutes * MINUTE
                rise = (1 - cos(2 * pi * (at - self.started_ms) / period)) / 2
                yield {
                    "type": ENV, "source": "simulated_environment", "event_id": f"simulated_environment:{at}",
                    "ts_ms": at, "data_origin": "simulated", "status": "valid",
                    "co2_ppm": round(self.settings.simulation_co2_base_ppm + self.co2_swing * rise),
                    "temperature_c": round(
                        self.settings.simulation_temperature_base_c + self.settings.simulation_temperature_swing_c * rise, 2,
                    ),
                    "humidity_pct": round(
                        self.settings.simulation_humidity_base_pct + self.settings.simulation_humidity_swing_pct * rise, 2,
                    ),
                }
