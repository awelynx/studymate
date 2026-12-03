"""SQLite provenance, versions and update records for personal adapters."""

import asyncio
from datetime import UTC, datetime
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import milliseconds, parse_config
from .decision_model import ACTIONS, MODEL_VERSION
from .exploration import EXPLORATION
from .fast_decisions import MODEL_ACTIONS, DecisionEngine, adapter_point, map_features
from .personal_adapter import Adapter, Label, Replay, WEAK_LABEL, fit_candidates
from .storage import encode

SCHEMA = """
CREATE TABLE IF NOT EXISTS adapter_probe_snapshots (
    probe_id TEXT PRIMARY KEY REFERENCES probes(probe_id) ON DELETE CASCADE,
    snapshot TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS adapter_pending (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS adapter_versions (
    ordinal INTEGER PRIMARY KEY,
    base_sha256 TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('linear','tree')),
    artifact BLOB NOT NULL,
    document TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS adapter_current (
    base_sha256 TEXT PRIMARY KEY,
    ordinal INTEGER REFERENCES adapter_versions(ordinal),
    revision INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS adapter_updates (
    seq INTEGER PRIMARY KEY,
    base_sha256 TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    document TEXT NOT NULL,
    UNIQUE(base_sha256, session_id)
);
CREATE TABLE IF NOT EXISTS adapter_seen_labels (
    base_sha256 TEXT NOT NULL,
    label_id TEXT NOT NULL,
    PRIMARY KEY(base_sha256, label_id)
);
"""
ACTION_LABELS = {product: action for action, product in MODEL_ACTIONS.items()}
MONITOR_RUNS = 5


class AdapterUnavailable(ValueError):
    pass


class UnknownAdapter(LookupError):
    pass


def local_hour(ts_ms, timezone):
    try:
        zone = ZoneInfo(timezone) if timezone else UTC
    except ZoneInfoNotFoundError:
        zone = UTC
    return datetime.fromtimestamp(ts_ms / 1000, zone).hour


def historical_snapshot(raw, mode, ts_ms, timezone):
    snapshot = json.loads(raw)
    if snapshot.get("interaction_mode") is None:
        snapshot["interaction_mode"] = mode
    snapshot.setdefault("local_hour", local_hour(ts_ms, timezone))
    snapshot.setdefault("conversation_active", bool(snapshot.get("deferred_suggestion")))
    snapshot.setdefault("device_environment", not snapshot.get("environment_available", False)
                        and snapshot.get("environment_source") == "device")
    return snapshot


def historical_config(payload, fallback):
    if payload is None:
        return fallback
    data = json.loads(payload)
    data["policy"].setdefault("repeated_rejection_cooldown_seconds", 900)
    try:
        return parse_config(data)
    except (KeyError, TypeError, ValueError):
        return fallback


def labels_from_store(store, model, default_config, cutoff):
    """Read feedback for ended sessions and resolve the condition at each response point."""
    sessions = {}
    for row in store.db.execute(
        "SELECT s.session_id,m.timezone,p.configuration FROM sessions s "
        "LEFT JOIN session_metadata m USING(session_id) LEFT JOIN profiles p ON p.version=m.config_version "
        "WHERE s.ended_ms<=? AND s.data_origin='real'", (cutoff,),
    ):
        session_id = row["session_id"]
        if store.personal_evidence_session(session_id):
            sessions[session_id] = row["timezone"], historical_config(row["configuration"], default_config)
    labels, channel_counts = [], {}

    def append(session_id, label_id, when, raw, mode, target, *, energy=None, candidate=None, strength=None):
        timezone, config = sessions[session_id]
        snapshot = historical_snapshot(raw, mode, when, timezone)
        if (snapshot.get("contains_simulated_data") or snapshot.get("contains_replay_data")
                or snapshot.get("config_profile") == "demo" or not snapshot.get("goal_ms")):
            return False
        if energy is not None:
            snapshot.update(recent_energy=energy, energy_answered_ms=when)
        try:
            card, _ = map_features(snapshot, when, model.env_defaults)
            point = adapter_point(card, snapshot, when, config, candidate)
        except (KeyError, TypeError, ZeroDivisionError):
            # Standalone legacy runner records may lack required service conditions.
            return False
        labels.append(Label(label_id, when, point, target, strength))
        return True

    for row in store.db.execute(
        "SELECT d.session_id,d.ts_ms,d.snapshot,d.interaction_mode,d.candidate,d.action,d.variant,f.feedback_id,"
        "f.response,f.exploration_choice,o.channel,d.decision_id FROM feedback f JOIN outputs o ON o.output_id=f.decision_id "
        "JOIN decisions d ON d.decision_id=o.output_id WHERE f.ts_ms<=? AND f.response IN ('accept','wait','reject')",
        (cutoff,),
    ):
        if row["session_id"] not in sessions:
            continue
        if row["action"] == EXPLORATION:
            target = (row["exploration_choice"] or WEAK_LABEL) if row["response"] == "accept" else "silent"
            append(row["session_id"], f"exploration:{row['decision_id']}:{target}", row["ts_ms"], row["snapshot"],
                   row["interaction_mode"], target, candidate=row["candidate"], strength=1.0)
            continue
        action = ACTION_LABELS.get((row["action"], row["variant"]))
        if action not in ACTIONS[1:]:
            continue
        if not append(
            row["session_id"], f"feedback:{row['feedback_id']}", row["ts_ms"], row["snapshot"],
            row["interaction_mode"], action if row["response"] == "accept" else "silent", candidate=row["candidate"],
        ):
            continue
        channels = {item[0] for item in store.db.execute(
            "SELECT target FROM hardware_actions WHERE decision_id=? AND result='ok' "
            "AND target IN ('speaker','oled','servo')", (row["decision_id"],),
        )}
        for channel in channels or {row["channel"]}:
            counts = channel_counts.setdefault(channel, {"accepted": 0, "answered": 0})
            counts["answered"] += 1
            counts["accepted"] += row["response"] == "accept"

    for row in store.db.execute(
        "SELECT p.*,a.snapshot AS captured FROM probes p LEFT JOIN adapter_probe_snapshots a USING(probe_id) "
        "WHERE p.status='answered' AND p.answered_ms<=? AND COALESCE(p.suitability,CASE p.suitable "
        "WHEN 1 THEN 'yes' WHEN 0 THEN 'no' END) IN ('yes','no')", (cutoff,),
    ):
        session_id, at = row["session_id"], row["answered_ms"]
        if session_id not in sessions:
            continue
        raw, mode = row["captured"], None
        if raw is None:
            threshold = milliseconds(sessions[session_id][1].state.signal_seconds)
            older = store.db.execute(
                "SELECT snapshot,interaction_mode,ts_ms FROM decisions WHERE session_id=? AND ts_ms BETWEEN ? AND ? "
                "ORDER BY ts_ms DESC,rowid DESC LIMIT 1", (session_id, at - threshold, at),
            ).fetchone()
            if older is None:
                continue
            raw, mode = older["snapshot"], older["interaction_mode"]
        yes = row["suitability"] == "yes" if row["suitability"] is not None else row["suitable"] == 1
        append(session_id, f"probe:{row['probe_id']}", at, raw, mode, WEAK_LABEL if yes else "silent",
               energy=row["energy"])
    for counts in channel_counts.values():
        counts["acceptance_rate"] = counts["accepted"] / counts["answered"]
    return sorted(labels, key=lambda item: (item.ts_ms, item.id)), channel_counts


def version_name(ordinal):
    return MODEL_VERSION if ordinal is None else f"{MODEL_VERSION}+p{ordinal}"


class AdapterStore:
    def __init__(self, store, engine):
        self.store, self.engine = store, engine
        self.db = store.db
        self.model = engine.model
        self.sha256 = self.model.sha256 if self.model else None
        if self.sha256:
            self.engine.active_adapter = self.version(self.current()[0])
        self.update_lock = asyncio.Lock()

    def current(self):
        row = self.db.execute(
            "SELECT ordinal,revision FROM adapter_current WHERE base_sha256=?", (self.sha256,),
        ).fetchone()
        return (version_name(row["ordinal"]), row["revision"]) if row else (MODEL_VERSION, 0)

    def version(self, name):
        if not self.sha256:
            raise AdapterUnavailable("decision model unavailable")
        if name == MODEL_VERSION:
            return name, None
        row = self.db.execute(
            "SELECT kind,artifact,document FROM adapter_versions WHERE base_sha256=? AND ?=(? || '+p' || ordinal)",
            (self.sha256, name, MODEL_VERSION),
        ).fetchone()
        if row is None:
            raise UnknownAdapter(name)
        saturated = json.loads(row["document"])["saturated"]
        if row["kind"] == "linear":
            model = self.model.np.asarray(json.loads(row["artifact"]), dtype=float)
        else:
            from xgboost import Booster

            model = Booster(params={"nthread": 1})
            model.load_model(bytearray(row["artifact"]))
            model.set_param({"nthread": 1})
        return name, Adapter(row["kind"], model, saturated)

    def activate(self, ordinal, *, reason):
        self.db.execute(
            "INSERT INTO adapter_current VALUES(?,?,1) ON CONFLICT(base_sha256) "
            "DO UPDATE SET ordinal=excluded.ordinal,revision=revision+1", (self.sha256, ordinal),
        )
        self.store.add_stream("decision_model_changed", {
            "version": version_name(ordinal), "ordinal": ordinal or 0, "reason": reason,
        })

    def rollback(self, name, *, source="panel"):
        version = self.version(name)
        ordinal = None if name == MODEL_VERSION else int(name.removeprefix(f"{MODEL_VERSION}+p"))
        with self.store.transaction():
            self.activate(ordinal, reason="cli" if source == "cli" else "rollback")
        self.engine.active_adapter = version
        return {"current_version": name, "ordinal": ordinal or 0}

    def last_update(self):
        row = self.db.execute(
            "SELECT document FROM adapter_updates WHERE base_sha256=? ORDER BY seq DESC LIMIT 1", (self.sha256,),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def versions(self):
        if not self.sha256:
            return {"current_version": None, "current_ordinal": None, "versions": [], "last_update": None}
        versions = [{"version": MODEL_VERSION, "ordinal": 0, "kind": "base"}]
        for row in self.db.execute(
            "SELECT ordinal,document FROM adapter_versions WHERE base_sha256=? ORDER BY ordinal", (self.sha256,),
        ):
            card = json.loads(row["document"])
            for change in card["changes"]:
                for locale in ("en", "zh"):
                    change[locale] = re.sub(r"-(?=\d)", "−", change[locale])
            versions.append(card | {"ordinal": row["ordinal"]})
        return {
            "current_version": self.engine.version,
            "current_ordinal": next(item["ordinal"] for item in versions if item["version"] == self.engine.version),
            "versions": versions, "last_update": self.last_update(),
        }

    def monitor(self):
        latest = self.last_update() or {}
        reasons = []
        if latest.get("no_improvement_streak", 0) >= MONITOR_RUNS:
            reasons.append("replay_loss_not_improved")
        if latest.get("saturation_streak", 0) >= MONITOR_RUNS:
            reasons.append("adapter_at_constraint")
        return reasons

    async def update(self, session_id):
        if not self.sha256 or not self.store.personal_evidence_session(session_id):
            return
        async with self.update_lock:
            if self.db.execute(
                "SELECT 1 FROM adapter_updates WHERE base_sha256=? AND session_id=?", (self.sha256, session_id),
            ).fetchone():
                return
            seen = {row[0] for row in self.db.execute(
                "SELECT label_id FROM adapter_seen_labels WHERE base_sha256=?", (self.sha256,),
            )}
            while True:
                now = self.store.clock()
                labels, channels = labels_from_store(self.store, self.model, self.engine.config, now)
                unseen = {label.id for label in labels} - seen
                if not unseen:
                    return
                current = self.current()
                adapter = self.version(current[0])[1]
                result = await asyncio.to_thread(assess, self.model, labels, now, adapter)
                with self.store.transaction():
                    if not self.db.execute("SELECT 1 FROM sessions WHERE session_id=?", (session_id,)).fetchone() or (
                        not self.store.personal_evidence_session(session_id)
                    ):
                        return
                    if current != self.current():
                        continue
                    fresh, fresh_channels = labels_from_store(self.store, self.model, self.engine.config, now)
                    if fresh != labels or fresh_channels != channels:
                        continue
                    activated = self.record(session_id, now, current[0], adapter, result, channels, unseen)
                if activated:
                    self.engine.active_adapter = activated
                return

    def record(self, session_id, now, current, current_adapter, result, channels, unseen):
        baseline, candidates, winner, chosen, changes = result
        last = self.last_update() or {}
        improved = winner is not None and candidates[winner]["metrics"]["log_loss"] < baseline["log_loss"]
        effective = chosen or current_adapter
        saturated = bool(effective and effective.saturated)
        version = current
        activated = None
        if chosen:
            ordinal = self.db.execute("SELECT COALESCE(MAX(ordinal),0)+1 FROM adapter_versions").fetchone()[0]
            version = version_name(ordinal)
            version_data = {
                "version": version, "parent_version": current, "kind": chosen.kind, "created_ms": now,
                "new_labels": len(unseen), "changes": changes, "before": baseline,
                "after": candidates[winner]["metrics"], "channel_acceptance": channels, "saturated": saturated,
            }
            artifact = encode(chosen.model.tolist()).encode() if chosen.kind == "linear" else bytes(chosen.model.save_raw())
            self.db.execute("INSERT INTO adapter_versions VALUES(?,?,?,?,?)",
                            (ordinal, self.sha256, chosen.kind, artifact, encode(version_data)))
            self.activate(ordinal, reason="update")
            activated = version, chosen
        document = {
            "created_ms": now, "previous_version": current, "current_version": version, "baseline": baseline,
            "candidates": candidates, "new_labels": len(unseen), "channel_acceptance": channels,
            "no_improvement_streak": 0 if improved else last.get("no_improvement_streak", 0) + 1,
            "saturation_streak": last.get("saturation_streak", 0) + 1 if saturated else 0,
        }
        self.db.execute("INSERT INTO adapter_updates(base_sha256,session_id,document) VALUES(?,?,?)",
                        (self.sha256, session_id, encode(document)))
        self.db.executemany("INSERT OR IGNORE INTO adapter_seen_labels VALUES(?,?)",
                            ((self.sha256, label_id) for label_id in unseen))
        return activated

    def explain_saved(self, details):
        base, personalized = details.get("base_probabilities"), details.get("personalized_probabilities")
        if base is None or personalized is None:
            return None
        version, card = details.get("model_version"), details.get("feature_values")
        adapter = None
        if version != MODEL_VERSION:
            if card is None:
                return None
            try:
                _, adapter = self.version(version)
            except (AdapterUnavailable, UnknownAdapter):
                return None
        try:
            return self.engine.explain_contributions(card, details["snapshot"], adapter, base, personalized)
        except (KeyError, TypeError, ZeroDivisionError):
            return None

    def compare(self, decision, left, right):
        version_pairs = [self.version(left), self.version(right)]
        history = self.db.execute(
            "SELECT d.snapshot,d.interaction_mode,m.timezone,p.configuration FROM decisions d "
            "LEFT JOIN session_metadata m USING(session_id) LEFT JOIN profiles p ON p.version=d.config_version "
            "WHERE d.decision_id=?", (decision.decision_id,),
        ).fetchone()
        config = historical_config(history["configuration"], self.engine.config)
        snapshot = historical_snapshot(history["snapshot"], history["interaction_mode"], decision.ts_ms, history["timezone"])
        if decision.rule == "environment_missing":
            snapshot["device_environment"] = True
        engine = DecisionEngine(config, self.model)
        results = []
        for pair in version_pairs:
            try:
                action, diagnostics = engine.evaluate(
                    snapshot, decision.ts_ms, decision.candidate, adapter_version=pair, include_contributions=False,
                )
            except (KeyError, TypeError, ZeroDivisionError) as error:
                raise ValueError("historical decision lacks replay conditions") from error
            if decision.candidate == "goal_reached_without_pause":
                selected, variant, rule = "deferred", None, decision.rule
            elif snapshot["device_environment"] and not snapshot["environment_available"] and action.variant == "ventilate":
                selected, variant, rule = "silent", None, "environment_missing"
            elif snapshot["conversation_active"] and action.action in ("suggest_break", "suggest_wrapup", "selfcheck"):
                selected, variant, rule = "deferred", None, "conversation_active"
            else:
                selected, variant, rule = action.action, action.variant, action.rule
            results.append({
                "version": pair[0], "action": selected, "variant": variant, "rule": rule,
                "base_probabilities": diagnostics["base_probabilities"],
                "personalized_probabilities": diagnostics["personalized_probabilities"],
            })
        return {"decision_id": decision.decision_id, "left": results[0], "right": results[1]}


def assess(model, labels, now, current):
    replay = Replay(model, labels, now)
    baseline, reports, winner, candidates, before = fit_candidates(replay, current)
    chosen, after = candidates[winner] if winner else (None, None)
    changes = replay.changes(before, after) if chosen else []
    return baseline, reports, winner, chosen, changes
