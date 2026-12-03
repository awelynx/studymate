"""Apply local voice intents and describe the resulting study state."""

from dataclasses import dataclass
from datetime import timedelta
from importlib.resources import files
import json

from .events import SESSION
from .session_records import phase_intervals
from .service_types import StartInput
from .voice_intents import IntentClassifier, SMALL, TENS, duration_and_topic, normalized


TEMPLATES = json.loads(files(__package__).joinpath("voice_intent_templates.json").read_text())


def english(number):
    if int(number) != number:
        whole, decimal = str(number).split(".")
        return english(int(whole)) + " point " + " ".join(SMALL[int(digit)] for digit in decimal)
    number = int(number)
    if number < 20:
        return SMALL[number]
    if number < 100:
        return TENS[number // 10] + (f"-{english(number % 10)}" if number % 10 else "")
    divisor, label = (100, "hundred") if number < 1000 else (1000, "thousand")
    return f"{english(number // divisor)} {label}" + (f" {english(number % divisor)}" if number % divisor else "")


def capitalize(text):
    return text[:1].upper() + text[1:]


def counted(number, noun):
    return f"{english(number)} {noun}{'' if number == 1 else 's'}"


def duration(ms):
    return counted((ms + 30_000) // 60_000, "minute")


def yesterday_duration(ms):
    hours, minutes = divmod((ms + 30_000) // 60_000, 60)
    if not hours:
        return counted(minutes, "minute")
    words = "an hour" if hours == 1 else counted(hours, "hour")
    return words + (f" and {counted(minutes, 'minute')}" if minutes else "")


def window_breaks(count):
    return {1: "once", 2: "twice"}.get(count) or f"{english(count)} times"


def spoken_list(values):
    return values[0] if len(values) == 1 else ", ".join(values[:-1]) + " and " + values[-1]


@dataclass
class IntentState:
    pending: tuple[str, float | None, str | None] | None = None
    cue: tuple[list[str], str, bool] | None = None


class VoiceCommands:
    def __init__(self, service):
        self.service = service
        self.classifier = IntentClassifier(service.settings)
        self.variants = {}

    def phrase(self, intent, **slots):
        variants = TEMPLATES[intent]
        index = self.variants.get(intent, 0)
        self.variants[intent] = (index + 1) % len(variants)
        return variants[index].format(**slots)

    async def reply(self, text, state):
        state.cue = None
        pending, state.pending = state.pending, None
        if pending:
            phase, amount, topic = pending
            if phase == "duration":
                number, supplied = duration_and_topic(text, awaiting=True)
                if number is not None:
                    return self.start(number, supplied or topic, state)
            else:
                intent, _ = await self.classifier.classify(text)
                if intent == "accept":
                    return self.start(amount, topic, state, confirmed=True)
                if intent == "decline":
                    return "Okay. I haven't started a session."
                return self.apply(intent, text, state)
        intent, _ = await self.classifier.classify(text)
        return self.apply(intent, text, state)

    def apply(self, intent, text, state):
        if intent == "none":
            return None
        if intent == "start_session":
            number, topic = duration_and_topic(text)
            return self.start(number, topic, state)
        if intent == "stop_session":
            return self.stop(state)
        if intent in ("pause", "resume"):
            try:
                self.service.session(intent)
            except ValueError:
                return f"I couldn't {intent} the study session."
        if intent in ("accept", "decline"):
            decision = self.pending_reminder()
            if decision is None:
                return self.phrase("no_reminder")
            try:
                self.service.feedback("accept" if intent == "accept" else "wait", decision_id=decision.decision_id,
                                      correct_state=None, source="voice", word_count=len(normalized(text).split()))
            except ValueError:
                return "I couldn't record that response."
            if intent == "accept" and decision.variant != "ventilate":
                return self.phrase("accept_other")
        if intent in ("today_stats", "yesterday_summary"):
            return self.stats(intent)
        if intent in ("mode_focus", "mode_buddy"):
            self.service.set_interaction_mode("focus" if intent == "mode_focus" else "buddy", source="voice")
        return self.phrase(intent)

    def start(self, amount, topic, state, *, confirmed=False):
        if self.service.session_id:
            return "A study session is already running."
        if amount is None:
            state.pending = ("duration", None, topic)
            return self.phrase("need_duration")
        if amount <= 0:
            return "I couldn't start a session with that duration."
        if not 5 <= amount <= 180 and not confirmed:
            state.pending = ("confirmation", amount, topic)
            return self.phrase("confirm_duration", duration=counted(amount, "minute"))
        try:
            self.service.session("start", StartInput(goal_minutes=float(amount), note=topic))
        except (ValueError, OverflowError):
            return "I couldn't start the study session."
        minutes, seconds = divmod(round(amount * 60), 60)
        state.cue = (["Focus", f"{minutes}:{seconds:02}"], "happy", True)
        amount_text = counted(amount, "minute")
        return self.phrase("start_session" if topic else "start_without_topic", topic=topic,
                           duration=amount_text, duration_cap=capitalize(amount_text))

    async def play_cue(self, state):
        if state.cue is not None:
            lines, expression, raise_hand = state.cue
            state.cue = None
            await self.service.actions.voice_cue(lines, expression, raise_hand=raise_hand)

    def stop(self, state):
        session_id = self.service.session_id
        if session_id is None:
            return "There is no active study session."
        try:
            self.service.session("stop")
        except ValueError:
            return "I couldn't end the study session."
        session = self.service.db.execute("SELECT started_ms,ended_ms FROM sessions WHERE session_id=?", (session_id,)).fetchone()
        spans, count = self.study_time(session_id, **dict(session))
        effective = sum(spans)
        windows = self.accepted_windows(session_id)
        extras = []
        if count:
            extras.append(counted(count, "break"))
        if windows:
            extras.append("fresh air " + window_breaks(windows))
        state.cue = ([f"{(effective + 30_000) // 60_000} min focus", "Saved"], "happy", False)
        total = duration(effective)
        return self.phrase("stop_session", total=total, total_cap=capitalize(total),
                           extras=(", " + ", and ".join(extras)) if len(extras) > 1 else " and " + extras[0] if extras else "")

    def study_time(self, session_id, started_ms, ended_ms):
        events = self.service.store.session_events(session_id)
        if ended_ms is None:
            ended_ms = self.service.store.clock()
            events.append({"type": SESSION, "action": "stop", "source": "sm", "applied_ms": ended_ms})
        active, rests, _ = phase_intervals(events, started_ms, ended_ms)
        return [right - left for left, right in active], rests

    def accepted_windows(self, session_id):
        return self.service.db.execute("SELECT COUNT(*) FROM feedback f JOIN decisions d USING(decision_id) "
                                       "WHERE f.session_id=? AND f.response='accept' AND d.variant='ventilate'",
                                       (session_id,)).fetchone()[0]

    def stats(self, intent):
        service = self.service
        now = service.store.clock()
        today = service.date_of(now, service.zone_name)
        if intent == "today_stats":
            sessions = service.today()
            spans = []
            for session in sessions:
                active, _ = self.study_time(session["session_id"], session["started_ms"], session["ended_ms"])
                spans.extend(active)
            total = duration(sum(spans))
            return self.phrase(intent, total=total, total_cap=capitalize(total), sessions=counted(len(sessions), "session"),
                               longest=duration(max(spans, default=0)))
        yesterday = today - timedelta(days=1)
        records = [row for row in service.db.execute("SELECT s.session_id,s.note,s.started_ms,s.ended_ms,m.timezone FROM sessions s "
                                                    "LEFT JOIN session_metadata m USING(session_id) "
                                                    "WHERE s.ended_ms IS NOT NULL ORDER BY s.started_ms,s.rowid")
                   if service.date_of(row["started_ms"], row["timezone"] or service.zone_name) == yesterday]
        if not records:
            return self.phrase("yesterday_empty")
        topics = spoken_list(list(dict.fromkeys(record["note"] or "an untitled study session" for record in records)))
        windows = sum(self.accepted_windows(record["session_id"]) for record in records)
        elapsed = sum(sum(self.study_time(r["session_id"], r["started_ms"], r["ended_ms"])[0]) for r in records)
        window_note = {0: "", 1: " You took one window break.", 2: " You took both window breaks."}.get(windows)
        if window_note is None:
            window_note = f" You took {counted(windows, 'window break')}."
        return self.phrase(intent, topics=topics, topics_cap=capitalize(topics),
                           total=yesterday_duration(elapsed), window_note=window_note)

    def pending_reminder(self):
        if not self.service.session_id:
            return None
        return next((d for d in reversed(self.service.decisions(self.service.session_id))
                     if d.emitted and not d.feedback_answered and d.action in {"suggest_break", "suggest_wrapup", "selfcheck"}), None)
