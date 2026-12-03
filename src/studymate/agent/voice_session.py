"""Recognize explicit local voice commands and ground spoken confirmations."""

import re

from .voice_input import words


ACTION_TOOLS = {"start_study", "end_study"}
UNVERIFIED = "I couldn't verify that study-session change."

# Recognize affirmative reports in the local model's English replies. Split clauses so a
# negative report about one action cannot make a separate affirmative report safe to play.
CLAUSE = re.compile(r"[;,.!?]|\bbut\b|\band\s+(?=i\b|we\b|your\b|the\b)", re.IGNORECASE)
HEDGED = re.compile(r"\b(?:not|never|cannot|cant|couldnt|havent|hasnt|didnt|wont|will|would|should|can|could|if|please)\b")
SESSION_NOUN = re.compile(r"\b(?:sessions?|studying|study timer|study time)\b")
COMPLETED = {
    "start": re.compile(r"\b(?:started|begun|began|kicked off|set up|underway|now (?:running|active)|all set to study)\b"),
    "stop": re.compile(r"\b(?:ended|stopped|finished|concluded|completed|closed|wrapped up|(?:is|now) over|now done|no longer (?:running|active))\b"),
    "pause": re.compile(r"\b(?:paused|on hold|put on hold)\b"),
    "resume": re.compile(r"\b(?:resumed|restarted|continued|back in progress|running again|active again)\b"),
}


def spoken_action_claims(sentence):
    claims = set()
    session_context = SESSION_NOUN.search(" ".join(words(sentence)))
    for clause in CLAUSE.split(sentence):
        text = " ".join(words(clause))
        if HEDGED.search(text):
            continue
        if session_context or re.match(r"(?:i|ive|we|weve)(?: have| just)?\s+", text):
            for operation, pattern in COMPLETED.items():
                if pattern.search(text):
                    claims.add(operation)
    return claims
