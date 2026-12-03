import json
from hashlib import sha256
from uuid import uuid4

from pydantic import ValidationError

from .service_store import ServiceStore
from .service_types import (
    ProfileAction, ProfileEntry, ProfileProposal, ProfileRebuild, ProfileVersion, ProfileVersionSummary, ProposalResult,
)
from .storage import encode


class Profile:
    def __init__(self, store: ServiceStore, max_entries: int, context_chars: int):
        self.store = store
        self.db = store.db
        self.max_entries = max_entries
        self.context_chars = context_chars

    def entries(self) -> list[ProfileEntry]:
        return [ProfileEntry.model_validate_json(row[0]) for row in self.db.execute(
            "SELECT document FROM profile_entries ORDER BY updated_ms DESC,rowid DESC",
        )]

    def get(self, entry_id: str) -> ProfileEntry | None:
        row = self.db.execute("SELECT document FROM profile_entries WHERE entry_id=?", (entry_id,)).fetchone()
        return ProfileEntry.model_validate_json(row[0]) if row else None

    def version(self, *, version=None, session_id=None) -> ProfileVersion | None:
        if version is not None:
            row = self.db.execute("SELECT * FROM profile_versions WHERE version=?", (version,)).fetchone()
        else:
            row = self.db.execute("SELECT * FROM profile_versions WHERE session_id=?", (session_id,)).fetchone()
        if row is None and version is not None:
            current = self.current_version()
            if current.version == version:
                return current
        if row is None:
            return None
        decision = self.db.execute(
            "SELECT settings FROM profile_decision_inputs WHERE version=?", (row["version"],),
        ).fetchone()
        return ProfileVersion(
            version=row["version"], session_id=row["session_id"], cutoff_ms=row["cutoff_ms"],
            entries=json.loads(row["entries"]), **(json.loads(decision[0]) if decision else {}),
        )

    def freeze(self, session_id: str, cutoff_ms: int, decision_inputs: dict) -> None:
        entries = [entry.model_dump(exclude_none=True) for entry in self.entries()]
        version = sha256(encode([session_id, cutoff_ms, entries, decision_inputs]).encode()).hexdigest()
        inserted = self.db.execute(
            "INSERT OR IGNORE INTO profile_versions VALUES(?,?,?,?)",
            (version, session_id, cutoff_ms, encode(entries)),
        )
        if inserted.rowcount:
            self.db.execute("INSERT INTO profile_decision_inputs VALUES(?,?)", (version, encode(decision_inputs)))

    def current_version(self) -> ProfileVersion:
        entries = self.entries()
        # An absent translation keeps the same hash as the legacy entry.
        digest = sha256(encode([entry.model_dump(exclude_none=True) for entry in entries]).encode()).hexdigest()
        return ProfileVersion(
            version=digest, session_id=None, cutoff_ms=max((item.updated_ms for item in entries), default=0),
            entries=entries,
        )

    def versions(self) -> list[ProfileVersionSummary]:
        current = self.current_version()
        frozen = self.db.execute(
            "SELECT version,session_id,cutoff_ms FROM profile_versions ORDER BY cutoff_ms DESC,rowid DESC",
        )
        return [
            ProfileVersionSummary(version=current.version, session_id=None, cutoff_ms=current.cutoff_ms, frozen=False),
            *(ProfileVersionSummary(**dict(row), frozen=True) for row in frozen),
        ]

    def current(self, session_id: str | None) -> tuple[str, list[ProfileEntry]]:
        profile = (self.version(session_id=session_id) if session_id else None) or self.current_version()
        return profile.version, profile.entries

    def context(self, session_id: str | None) -> tuple[str, str]:
        version, entries = self.current(session_id)
        # Count the whole injected text, including record IDs and evidence.
        selected = []
        used = len("[]")
        for item in entries:
            if item.status == "retired":
                continue
            detail = encode(item.model_dump(exclude_none=True))
            if used + len(detail) + bool(selected) > self.context_chars:
                continue
            used += len(detail) + bool(selected)
            selected.append(detail)
        return version, "[" + ",".join(selected) + "]"

    def reject_invalid_tool(self, raw: str, session_id: str | None) -> None:
        try:
            payload = json.loads(raw)
            encode(payload)
        except (ValueError, RecursionError):
            payload = raw
        with self.store.transaction():
            self.audit(payload, "chat", self.store.clock(), None, "invalid_structure", session_id)

    def propose(
        self, raw: object, source: str, *, allowed_evidence: set[str] | None = None,
        session_id: str | None = None,
    ) -> ProposalResult:
        with self.store.transaction():
            return self.propose_in_transaction(
                raw, source, allowed_evidence=allowed_evidence, session_id=session_id,
            )

    def propose_in_transaction(
        self, raw: object, source: str, *, allowed_evidence: set[str] | None = None,
        session_id: str | None = None, invalidate: bool = False,
    ) -> ProposalResult:
        now = self.store.clock()
        entry_id = None
        action = None
        reason = None
        try:
            proposal = ProfileProposal.model_validate(raw)
        except ValidationError:
            reason = "invalid_structure"
        else:
            entry_id = uuid4().hex if proposal.action == "add" else proposal.entry_id
            action, reason = self.apply(proposal, source, entry_id, now, allowed_evidence, invalidate=invalidate)
        logged = {**raw, "action": "invalidate"} if invalidate else raw
        return self.audit(logged, source, now, entry_id, reason, session_id, action=action)

    def audit(
        self, raw, source, now, entry_id, reason, session_id, *, action: ProfileAction | None = None,
    ) -> ProposalResult:
        proposal_id = uuid4().hex
        self.db.execute(
            "INSERT INTO profile_proposals(proposal_id,proposed_ms,source,payload,entry_id,rejection,applied_action) "
            "VALUES(?,?,?,?,?,?,?)", (proposal_id, now, source, encode(raw), entry_id, reason, action),
        )
        if session_id is not None:
            self.db.execute("INSERT INTO session_profile_proposals VALUES(?,?)", (session_id, proposal_id))
        return ProposalResult(
            proposal_id=proposal_id, entry_id=entry_id if reason is None else None,
            status="rejected" if reason else "accepted", reason=reason, action=action,
        )

    def apply(
        self, proposal: ProfileProposal, source: str, entry_id: str | None, now: int,
        allowed_evidence: set[str] | None = None, *, invalidate: bool = False,
    ) -> tuple[ProfileAction | None, str | None]:
        if proposal.action == "add" and proposal.entry_id is not None:
            return None, "invalid_structure"
        if proposal.action != "retire":
            if not proposal.text or not proposal.text.strip() or proposal.category is None:
                return None, "invalid_structure"
            if proposal.text_en is not None and not proposal.text_en.strip():
                return None, "invalid_structure"
            if len(proposal.text) > 200:
                return None, "text_limit"
        if len(set(proposal.evidence)) != len(proposal.evidence):
            return None, "duplicate_evidence"
        current = self.get(entry_id) if entry_id is not None else None
        if proposal.action != "add" and (current is None or current.status == "retired"):
            return None, "entry_unavailable"
        missing = any(not self.store.evidence_exists(ref) for ref in proposal.evidence)
        if invalidate and (not missing or proposal.action != "retire" or current.evidence != proposal.evidence):
            return None, "invalid_invalidation"
        if missing and not invalidate:
            return None, "missing_evidence"
        if allowed_evidence is not None and not set(proposal.evidence) <= allowed_evidence:
            return None, "unrelated_evidence"
        if not invalidate and any(self.store.demo_evidence(ref) for ref in proposal.evidence):
            return None, "demo_evidence"
        if not invalidate and any(self.store.simulated_evidence(ref) for ref in proposal.evidence):
            return None, "simulated_evidence"
        if not invalidate and any(self.store.replay_evidence(ref) for ref in proposal.evidence):
            return None, "replay_evidence"

        if proposal.action == "add":
            needed = len(self.entries()) - self.max_entries + 1
            if needed > 0:
                retired = self.db.execute(
                    "SELECT entry_id FROM profile_entries WHERE status='retired' ORDER BY updated_ms,rowid LIMIT ?",
                    (needed,),
                ).fetchall()
                if len(retired) < needed:
                    return None, "entry_limit"
                self.db.executemany("DELETE FROM profile_entries WHERE entry_id=?", retired)

        status = "active" if source == "user" or proposal.sample_count >= 3 else "watching"
        if proposal.action == "retire":
            entry = current.model_copy(update={
                "status": "retired", "updated_ms": now, "source": current.source if invalidate else source,
            })
            outcome = "retired"
        else:
            text_en = proposal.text_en
            if current and proposal.text == current.text and text_en is None:
                text_en = current.text_en
            entry = ProfileEntry(
                entry_id=entry_id, text=proposal.text, text_en=text_en, category=proposal.category, evidence=proposal.evidence,
                sample_count=proposal.sample_count, source=source, status=status,
                created_ms=current.created_ms if current else now, updated_ms=now,
            )
            if current and entry.model_copy(update={"updated_ms": current.updated_ms}) == current:
                return "unchanged", None
            outcome = "created" if current is None else "updated"
        self.write(entry)
        return outcome, None

    def write(self, entry: ProfileEntry) -> None:
        self.db.execute(
            "INSERT INTO profile_entries VALUES(?,?,?,?) ON CONFLICT(entry_id) DO UPDATE SET "
            "document=excluded.document,status=excluded.status,updated_ms=excluded.updated_ms",
            (entry.entry_id, entry.model_dump_json(), entry.status, entry.updated_ms),
        )

    def user_edit(self, entry_id: str, text: str | None, *, session_id: str | None = None) -> ProposalResult:
        original = self.get(entry_id)
        return self.propose(dict(
            action="retire" if text is None else "update", entry_id=entry_id, text=text,
            category=original.category if original else "fact",
            evidence=original.evidence if original else [entry_id],
            sample_count=original.sample_count if original else 0,
        ), "user", session_id=session_id)

    def invalidate_missing(self) -> None:
        for entry in self.entries():
            if entry.status != "retired" and any(not self.store.evidence_exists(ref) for ref in entry.evidence):
                self.propose_in_transaction(
                    {"action": "retire", "entry_id": entry.entry_id, "evidence": entry.evidence,
                     "sample_count": entry.sample_count},
                    "consolidation", invalidate=True,
                )

    def rebuild(self) -> ProfileRebuild:
        with self.store.transaction():
            self.db.execute("DELETE FROM profile_entries")
            skipped = 0
            rows = self.db.execute(
                "SELECT * FROM profile_proposals WHERE rejection IS NULL ORDER BY seq",
            ).fetchall()
            for row in rows:
                raw = json.loads(row["payload"])
                if raw["action"] == "invalidate":
                    continue
                _, reason = self.apply(
                    ProfileProposal.model_validate(raw), row["source"], row["entry_id"], row["proposed_ms"],
                )
                if reason:
                    skipped += 1
            return ProfileRebuild(entries=len(self.entries()), skipped_proposals=skipped)
