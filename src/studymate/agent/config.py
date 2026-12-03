from dataclasses import dataclass
from hashlib import sha256
from importlib.resources import files
import json
import math
from pathlib import Path
import tomllib

STATES = ("engaged", "pause", "away", "unknown")


@dataclass(frozen=True)
class StateSettings:
    min_quality: float
    signal_seconds: float
    engaged_seconds: float
    pause_seconds: float
    away_seconds: float
    min_confirming_signals: int
    auto_away_rest_seconds: float
    history_seconds: float


@dataclass(frozen=True)
class EnvironmentSettings:
    valid_seconds: float
    high_ppm: float
    trend_seconds: float
    trend_rise_ppm: float
    trend_min_readings: int


@dataclass(frozen=True)
class PolicySettings:
    cooldown_seconds: float
    spacing_seconds: float
    max_suggestions: int
    ratio_cap: float
    duration_weight: float
    environment_weight: float
    load_weight: float
    accept_intercept: float
    accept_ratio_weight: float
    accept_rejection_weight: float
    score_threshold: float
    repeated_rejection_cooldown_seconds: float = 900


@dataclass(frozen=True)
class ProbeSettings:
    count: int
    earliest_fraction: float
    latest_fraction: float
    spacing_seconds: float


@dataclass(frozen=True)
class PerceptionSettings:
    bypass_stabilization: bool
    labels: dict[str, str]


@dataclass(frozen=True)
class Config:
    version: str
    payload: str
    labels: dict[str, str]
    perception_sources: dict[str, PerceptionSettings]
    state: StateSettings
    environment: EnvironmentSettings
    policy: PolicySettings
    probes: ProbeSettings


def load_config(path: str | Path | None = None) -> Config:
    data = tomllib.loads(files(__package__).joinpath("default.toml").read_text())
    if path is not None:
        return override_config(parse_config(data), tomllib.loads(Path(path).read_text()))
    return parse_config(data)


def override_config(base: Config, override: dict) -> Config:
    data = json.loads(base.payload)
    for key, value in override.items():
        if key not in data:
            raise ValueError(f"unknown configuration section: {key}")
        if key in ("version", "labels"):
            data[key] = value
        elif key == "perception_sources":
            sources = data[key]
            if not isinstance(value, dict) or value.keys() - sources.keys():
                raise ValueError("invalid perception source")
            for source, settings in value.items():
                if not isinstance(settings, dict) or settings.keys() - sources[source].keys():
                    raise ValueError(f"invalid perception configuration for {source}")
                sources[source].update(settings)
        else:
            if not isinstance(value, dict) or value.keys() - data[key].keys():
                raise ValueError(f"invalid configuration section: {key}")
            data[key].update(value)
    return parse_config(data)


def parse_config(data: dict) -> Config:
    if not isinstance(data["version"], str) or not data["version"].strip():
        raise ValueError("configuration version must be a nonempty string")
    labels = data["labels"]
    if not isinstance(labels, dict) or any(
        not label.strip() or state not in STATES[:3] for label, state in labels.items()
    ):
        raise ValueError("labels must map to engaged, pause or away")
    perception_sources = {}
    for source, settings in data["perception_sources"].items():
        mapping = settings["labels"]
        if type(settings["bypass_stabilization"]) is not bool:
            raise ValueError(f"{source}.bypass_stabilization must be a boolean")
        if not isinstance(mapping, dict) or any(not label.strip() or state not in STATES for label, state in mapping.items()):
            raise ValueError(f"{source}.labels must map to engaged, pause, away or unknown")
        perception_sources[source] = PerceptionSettings(**settings)
    for section in ("state", "environment", "policy", "probes"):
        for name, value in data[section].items():
            if type(value) not in (float, int) or not math.isfinite(value):
                raise ValueError(f"{section}.{name} must be a finite number")
            if name.endswith("_seconds") and value < 0:
                raise ValueError(f"{section}.{name} must be nonnegative")
    state = StateSettings(**data["state"])
    environment = EnvironmentSettings(**data["environment"])
    policy = PolicySettings(**data["policy"])
    probes = ProbeSettings(**data["probes"])
    if not 0 <= state.min_quality <= 1 or min(state.signal_seconds, state.history_seconds) <= 0:
        raise ValueError("invalid signal quality or window")
    if type(state.min_confirming_signals) is not int or state.min_confirming_signals < 2:
        raise ValueError("at least two confirming person signals are required")
    if state.auto_away_rest_seconds <= 0:
        raise ValueError("auto-away rest time must be positive")
    if (
        min(environment.valid_seconds, environment.trend_seconds) <= 0
        or type(environment.trend_min_readings) is not int
        or environment.trend_min_readings < 2
    ):
        raise ValueError("invalid environment window or reading count")
    if policy.ratio_cap <= 0 or type(policy.max_suggestions) is not int or policy.max_suggestions < 0:
        raise ValueError("invalid ratio cap or suggestion limit")
    if (
        type(probes.count) is not int or probes.count < 0
        or not 0 <= probes.earliest_fraction <= probes.latest_fraction <= 1
    ):
        raise ValueError("invalid probe count or window")
    payload = json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)
    version = f"{data['version']}+{sha256(payload.encode()).hexdigest()[:12]}"
    return Config(version, payload, labels, perception_sources, state, environment, policy, probes)


def milliseconds(seconds: float) -> int:
    return round(seconds * 1000)
