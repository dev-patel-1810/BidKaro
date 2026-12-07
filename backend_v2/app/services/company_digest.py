"""The learned note: prose written from a company's own relevance decisions.

The digest is the answer to "what has this company taught the matcher?". It is
generated from decisions a human actually made - a save, a "not relevant" or a
review decision - and it cites each one by phrase, notice title and date. It is
never hand-edited and never invented: with no decisions there is no note, and
with two decisions the note is two sentences long.

Why a note at all: the comparison prompt can carry the company's declared work
and its confirmed capabilities, but a repeated pattern across decisions
("lift maintenance is not our work", "court record digitisation is") is easier
to read as prose than as a list of saved ids. The note is sent to the model as
context, and its signature is part of the judgment cache key, so a new note
re-opens the rows an older answer hid.

The digest is not eligibility and it does not rank anything by itself. It is a
cache input and a human-readable audit trail.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.settings import get_settings
from app.core.time import utcnow
from app.models.corpus import Tender
from app.models.identity import Company
from app.models.intelligence import CompanyRelevanceDigest, CompanyRelevanceFeedback
from app.repositories.intelligence import (
    DigestRepository,
    DigestScheduleRepository,
    FeedbackRepository,
    stable_hash,
)

#: Bumped whenever the prose contract changes. A judgment stores the digest
#: signature, not this version, but the signature includes it so a contract
#: change also re-opens what an older note hid.
DIGEST_VERSION = "2026-12-02.1"

#: How many decisions the prose quotes individually. A bound keeps the note
#: readable; it is not a scoring threshold, and the signature still covers
#: every decision.
MAX_QUOTED_DECISIONS = 12

#: How many repeated phrases the closing paragraph names.
MAX_REPEATED_PHRASES = 6


def _when(value: datetime | None) -> str:
    if value is None:
        return "an earlier date"
    return value.strftime("%d %B %Y").lstrip("0")


def _phrase(row: CompanyRelevanceFeedback) -> str:
    terms = [str(item) for item in (row.matched_terms or []) if str(item).strip()]
    if not terms:
        terms = [str(item) for item in (row.work_types or []) if str(item).strip()]
    if not terms:
        return "the notice's own words"
    return ", ".join(dict.fromkeys(terms))


def _decision(row: CompanyRelevanceFeedback, tender: Tender | None) -> dict[str, Any]:
    moment = row.last_affirmed_at or row.created_at
    return {
        "tender_id": str(row.tender_id),
        "title": (tender.work_title if tender is not None else None) or "Untitled notice",
        "verdict": row.verdict,
        "phrase": _phrase(row),
        "matched_terms": list(row.matched_terms or []),
        "work_types": list(row.work_types or []),
        "source": row.source,
        "decided_at": moment.isoformat() if moment is not None else None,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
    }


def payload_signature(payload: dict[str, Any] | None) -> str:
    """The decision set, not the wording.

    A reworded note must not invalidate a correct answer, but adding, removing
    or changing a decision must. The signature is therefore over the decisions
    only, sorted so the same set always hashes the same.
    """

    decisions = (payload or {}).get("decisions") or []
    compact = sorted(
        (
            {
                "tender_id": str(item.get("tender_id") or ""),
                "verdict": str(item.get("verdict") or ""),
                "phrase": str(item.get("phrase") or ""),
            }
            for item in decisions
            if isinstance(item, dict)
        ),
        key=lambda item: (item["tender_id"], item["verdict"], item["phrase"]),
    )
    return stable_hash({"version": DIGEST_VERSION, "decisions": compact})


def _fold_units(value: str | None) -> set[str]:
    from app.discovery.work_text import folded_tokens

    return set(folded_tokens(value or ""))


def _canonical_phrase(value: str) -> str:
    """The narrowest stable form of a capability term.

    Plural and spelling variants collapse, word order is kept: "processing of
    data" and "data processing" are different phrases, and a decision about one
    must not silently rewrite the other. An empty phrase is the notice's own
    words and is scoped by the notice title instead.
    """

    from app.discovery.work_text import folded_tokens

    return " ".join(folded_tokens(value))


def decision_units(decision: dict[str, Any]) -> set[str]:
    """The words a decision is about, used to scope it to a notice."""

    terms = [
        str(item).strip()
        for item in (decision.get("matched_terms") or [])
        if str(item).strip()
    ]
    if not terms:
        terms = [
            str(item).strip()
            for item in (decision.get("work_types") or [])
            if str(item).strip()
        ]
    if not terms:
        terms = [str(decision.get("title") or "")]
    units: set[str] = set()
    for term in terms:
        units |= _fold_units(term)
    return units


def scoped_pairs(
    decisions: list[dict[str, Any]], tender: Tender
) -> list[tuple[str, str]]:
    """The phrase -> verdict pairs one notice actually depends on.

    A decision about lift maintenance must not re-open a document-scanning
    notice, and one about scanning must not re-open a lift notice. A pair counts
    only when the notice shares a significant word with it, or when the decision
    is about the same tender. That is the whole scope: the digest is global, the
    signature a notice is judged under is not.
    """

    work = _fold_units(
        " ".join(
            part
            for part in (tender.work_title, tender.work_type)
            if part
        )
    )
    tender_id = str(tender.id)
    pairs: set[tuple[str, str]] = set()
    for decision in decisions:
        units = decision_units(decision)
        same_tender = str(decision.get("tender_id") or "") == tender_id
        if not same_tender and not (units & work):
            continue
        phrase = (
            ", ".join(
                dict.fromkeys(
                    _canonical_phrase(str(item))
                    for item in (decision.get("matched_terms") or [])
                    if str(item).strip()
                )
            )
            or ", ".join(sorted(units))
        )
        pairs.add((phrase, str(decision.get("verdict") or "")))
    return sorted(pairs)


def scoped_signature(decisions: list[dict[str, Any]], tender: Tender) -> str:
    """The digest signature a single notice is judged under.

    It covers the canonical phrase -> verdict pairs that notice references, not
    the whole decision set, so a new decision re-opens only the answers whose
    question actually changed.
    """

    pairs = scoped_pairs(decisions, tender)
    if not pairs:
        # A notice that references no decided phrase depends on no note at all,
        # so it keeps the empty signature and is not re-opened by a decision
        # about a different kind of work.
        return ""
    return stable_hash({"version": DIGEST_VERSION, "pairs": pairs})


def _prose(
    company_name: str,
    decisions: list[dict[str, Any]],
    *,
    window_days: int,
) -> str:
    """Real sentences, one per decision, with no role-list shorthand."""

    if not decisions:
        return (
            f"{company_name} has not recorded a relevance decision yet. "
            "Save a notice, set one aside, or review a rejected notice, and "
            "this note will describe what the matcher learned from it. Until "
            "then the comparison reads only the declared brief and the "
            "confirmed capabilities."
        )

    kept = [item for item in decisions if item.get("verdict") == "relevant"]
    set_aside = [item for item in decisions if item.get("verdict") != "relevant"]
    quoted = decisions[:MAX_QUOTED_DECISIONS]

    paragraphs: list[str] = []
    paragraphs.append(
        f"Updated {_when(utcnow())}. This note is written from "
        f"{len(decisions)} relevance decision"
        f"{'' if len(decisions) == 1 else 's'} recorded for {company_name}: "
        f"{len(kept)} kept and {len(set_aside)} set aside. It is what the "
        "comparison reads before it looks at a new notice, and every sentence "
        "below cites the notice and the wording the decision was about."
    )

    for item in quoted:
        title = str(item.get("title") or "Untitled notice")
        phrase = str(item.get("phrase") or "the notice's own words")
        moment = str(item.get("decided_at") or "")
        try:
            moment = _when(datetime.fromisoformat(moment)) if moment else "an earlier date"
        except ValueError:
            moment = "an earlier date"
        if item.get("verdict") == "relevant":
            paragraphs.append(
                f'You kept "{title}" ({moment}). The notice matched your brief '
                f"on {phrase}, and you decided that kind of work belongs in "
                "your list. The comparison may treat a notice that repeats "
                "that wording as a real candidate."
            )
        else:
            paragraphs.append(
                f'You set "{title}" aside ({moment}). Its wording on {phrase} '
                "looked like your brief, but you decided the notice is a "
                "different kind of work. Similar wording is now a weak signal "
                "that lowers a notice; it never bans the words themselves."
            )

    repeated: Counter[str] = Counter()
    for item in decisions:
        for term in item.get("matched_terms") or []:
            term = str(term).strip()
            if term:
                repeated[term] += 1
    if repeated:
        ranked = sorted(repeated.items(), key=lambda pair: (-pair[1], pair[0]))
        named = ", ".join(
            f"'{term}' ({count} time{'' if count == 1 else 's'})"
            for term, count in ranked[:MAX_REPEATED_PHRASES]
        )
        paragraphs.append(
            f"Read together, the decisions repeat these phrases: {named}. A "
            "phrase that keeps appearing is the strongest thing this note can "
            "say, but it still never overrides a failed eligibility criterion."
        )

    if len(decisions) > len(quoted):
        paragraphs.append(
            f"The remaining {len(decisions) - len(quoted)} decision"
            f"{'' if len(decisions) - len(quoted) == 1 else 's'} are counted "
            "in the signature and in the totals above, even though they are "
            "not quoted here."
        )

    paragraphs.append(
        f"A decision stops counting {window_days} days after the last time it "
        "is affirmed. Saving or setting aside the same kind of work again "
        "resets that clock. The note is regenerated from the decisions, never "
        "edited by hand, so a reader can always trace a sentence back to a "
        "notice."
    )
    return "\n\n".join(paragraphs)


class DigestService:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.settings = get_settings()
        self.repository = DigestRepository(session)
        self.schedules = DigestScheduleRepository(session)
        self.feedback = FeedbackRepository(session)
        self._decision_cache: dict[uuid.UUID, list[dict[str, Any]]] = {}
        self._note_decision_cache: dict[uuid.UUID, list[dict[str, Any]]] = {}

    # ------------------------------------------------------------------ read
    def current(self, company_id: uuid.UUID) -> CompanyRelevanceDigest | None:
        return self.repository.current(company_id)

    def current_payload(self, company_id: uuid.UUID) -> dict[str, Any] | None:
        row = self.current(company_id)
        return dict(row.payload or {}) if row is not None else None

    def current_signature(self, company_id: uuid.UUID) -> str:
        row = self.current(company_id)
        if row is None:
            return ""
        return payload_signature(row.payload)

    def decisions(self, company_id: uuid.UUID) -> list[dict[str, Any]]:
        """Every current decision, newest first, with the notice title."""

        if company_id in self._decision_cache:
            return self._decision_cache[company_id]
        rows = self.session.execute(
            select(CompanyRelevanceFeedback, Tender)
            .outerjoin(Tender, Tender.id == CompanyRelevanceFeedback.tender_id)
            .where(
                CompanyRelevanceFeedback.company_id == company_id,
                CompanyRelevanceFeedback.expires_at > utcnow(),
            )
            .order_by(CompanyRelevanceFeedback.last_affirmed_at.desc())
        ).all()
        result = [_decision(row, tender) for row, tender in rows]
        self._decision_cache[company_id] = result
        return result

    def signature_for(self, company_id: uuid.UUID, tender: Tender) -> str:
        """The scoped signature one notice is judged under.

        ``""`` when feedback is off, so a base install keeps the old behaviour
        and does not carry a digest into a question it never asked.
        """

        if not self.settings.feedback_enabled:
            return ""
        return scoped_signature(self.note_decisions(company_id), tender)

    def signatures(
        self, company_id: uuid.UUID, tenders: list[Tender]
    ) -> dict[uuid.UUID, str]:
        """The scoped signature for each notice, reading the note once."""

        if not self.settings.feedback_enabled:
            return {tender.id: "" for tender in tenders}
        decisions = self.note_decisions(company_id)
        return {
            tender.id: scoped_signature(decisions, tender) for tender in tenders
        }

    def note_decisions(self, company_id: uuid.UUID) -> list[dict[str, Any]]:
        """The decisions the *current note* was written from.

        Live decisions are not used here on purpose: the note is rewritten in
        batches, and the comparison prompt carries the note. Until a batch is
        written, a new decision has not changed the question, so it must not
        re-open answers that are still correct.
        """

        if company_id in self._note_decision_cache:
            return self._note_decision_cache[company_id]
        payload = self.current_payload(company_id) or {}
        result = [
            item for item in payload.get("decisions") or [] if isinstance(item, dict)
        ]
        self._note_decision_cache[company_id] = result
        return result

    def reopened_count(self, company_id: uuid.UUID) -> int:
        """How many stored answers a new note would re-open.

        Only the answers whose own scoped signature changed count, so the
        number describes the blast radius of this note rather than the size of
        the judged corpus.
        """

        from app.models.understanding import TenderSimilarityJudgment
        from app.services.similarity import SIMILARITY_VERSION

        rows = self.session.execute(
            select(TenderSimilarityJudgment, Tender)
            .join(Tender, Tender.id == TenderSimilarityJudgment.tender_id)
            .where(TenderSimilarityJudgment.company_id == company_id)
        ).all()
        decisions = self.note_decisions(company_id)
        return sum(
            1
            for judgment, tender in rows
            if str(judgment.prompt_version or "") == SIMILARITY_VERSION
            and str(judgment.digest_signature or "")
            != scoped_signature(decisions, tender)
        )

    def pending(self, company_id: uuid.UUID) -> dict[str, int]:
        """Decisions the current note has not captured, and citations it lost."""

        active = {
            (item["tender_id"], item["verdict"]) for item in self.decisions(company_id)
        }
        payload = self.current_payload(company_id) or {}
        cited = {
            (str(item.get("tender_id") or ""), str(item.get("verdict") or ""))
            for item in payload.get("decisions") or []
            if isinstance(item, dict)
        }
        return {
            "new": len(active - cited),
            "expired": len(cited - active),
        }

    # --------------------------------------------------------------- schedule
    def _schedule_zone(self):
        try:
            return ZoneInfo(self.settings.digest_schedule_timezone)
        except (ZoneInfoNotFoundError, ValueError):
            return timezone.utc

    def next_due_at(self, company_id: uuid.UUID) -> datetime:
        """The next local midnight, staggered per company.

        A batch time is a promise, not an alarm: every company's note would
        otherwise start on the same second and the provider would see a spike
        exactly when the quota resets. The offset is derived from the company id
        so the same company keeps the same slot.
        """

        tz = self._schedule_zone()
        local = utcnow().astimezone(tz)
        midnight = (local + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        stagger = max(int(self.settings.digest_schedule_stagger_minutes), 0)
        offset = int(company_id) % (stagger + 1) if stagger else 0
        return (midnight + timedelta(minutes=offset)).astimezone(timezone.utc)

    def note_decision(self, company_id: uuid.UUID) -> dict[str, Any] | None:
        """Count a decision and mark the batch due once it is worth writing.

        Called inside the caller's transaction: a save that rolls back must not
        leave a phantom decision in the batch.
        """

        if not self.settings.feedback_enabled:
            return None
        row = self.schedules.get_or_create(company_id)
        row.pending = int(row.pending or 0) + 1
        threshold = max(int(self.settings.digest_batch_threshold), 1)
        if row.due_at is None and row.pending >= threshold:
            row.due_at = self.next_due_at(company_id)
        row.updated_at = utcnow()
        self.session.flush()
        return self.schedule_out(company_id)

    def schedule_out(self, company_id: uuid.UUID) -> dict[str, Any]:
        row = self.schedules.get(company_id)
        threshold = max(int(self.settings.digest_batch_threshold), 1)
        pending = int(getattr(row, "pending", 0) or 0)
        return {
            "pending": pending,
            "threshold": threshold,
            "due_at": (
                row.due_at.isoformat()
                if row is not None and row.due_at is not None
                else None
            ),
            "due": bool(row is not None and row.due_at is not None),
        }

    # --------------------------------------------------------------- generate
    def generate(
        self,
        company: Company,
        *,
        actor_user_id: uuid.UUID | None = None,
        commit: bool = True,
    ) -> CompanyRelevanceDigest:
        decisions = self.decisions(company.id)
        window = self.settings.feedback_expiry_days
        counts = {
            "relevant": sum(
                1 for item in decisions if item.get("verdict") == "relevant"
            ),
            "not_relevant": sum(
                1 for item in decisions if item.get("verdict") != "relevant"
            ),
        }
        payload = {
            "text": _prose(company.name, decisions, window_days=window),
            "decisions": decisions,
            "counts": counts,
            "generated_at": utcnow().isoformat(),
            "window_days": window,
            "rules_version": DIGEST_VERSION,
        }
        row = self.repository.create(
            company_id=company.id,
            payload=payload,
            prompt_version=DIGEST_VERSION,
            created_by=actor_user_id,
        )
        # The batch is cleared only by a successful write. A crashed or failed
        # generation leaves the decisions due, so the next pass retries them.
        self.schedules.clear(company.id)
        self._decision_cache.pop(company.id, None)
        self._note_decision_cache.pop(company.id, None)
        if commit:
            self.session.commit()
        else:
            self.session.flush()
        return row

    def purge_expired(self, company_id: uuid.UUID) -> int:
        count = self.feedback.purge_expired(company_id)
        self.session.commit()
        return count

    # ------------------------------------------------------------------- out
    @staticmethod
    def out(row: CompanyRelevanceDigest | None) -> dict[str, Any] | None:
        if row is None:
            return None
        payload = row.payload or {}
        return {
            "id": row.id,
            "version": row.version,
            "is_current": row.is_current,
            "source_kind": row.source_kind,
            "prompt_version": row.prompt_version,
            "text": payload.get("text") or "",
            "decisions": payload.get("decisions") or [],
            "counts": payload.get("counts") or {},
            "generated_at": payload.get("generated_at"),
            "window_days": payload.get("window_days"),
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    @classmethod
    def version_out(cls, row: CompanyRelevanceDigest) -> dict[str, Any]:
        payload = row.payload or {}
        return {
            "id": row.id,
            "version": row.version,
            "is_current": row.is_current,
            "source_kind": row.source_kind,
            "prompt_version": row.prompt_version,
            "counts": payload.get("counts") or {},
            "generated_at": payload.get("generated_at"),
            "created_at": row.created_at,
        }
