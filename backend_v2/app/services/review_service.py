"""The internal recall-review surface.

This is a development tool, not a customer feature. It exists so a human can
look at the two ways a real tender can be lost - the deterministic gate and the
AI answer - and disagree with either. The feature flag
(``FEATURES_REVIEW``) keeps it out of a shipped deployment.

The three tabs are deliberately different questions:

* ``rejected_rules`` - the gate looked at a notice that mentions the company's
  words and still said no (tier 7). This is where a missing work phrase shows
  up as a false negative.
* ``rejected_ai`` - the rules showed the notice and the comparison answered
  ``no``. The row is out of the default list until a human overrules it.
* ``pending`` - the row is visible but waiting for a check, or the model could
  not tell, or the model contradicted a whole core phrase (``parked``).

The only corrective action that teaches the matcher is "relevant because ...":
it names the phrase the notice uses and the brief is missing. A bare process
word or a phrase the notice does not contain is refused, because a made-up
phrase would only hide the real gap.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.core.errors import BadRequest, NotFound
from app.core.settings import Settings, get_settings
from app.core.time import utcnow
from app.discovery.roles import ROLE_ADJACENT
from app.discovery.work_text import contains
from app.models.corpus import Tender
from app.repositories.identity import AuditRepository
from app.repositories.intelligence import VerdictRepository
from app.repositories.understanding import SimilarityRepository
from app.services.company_brief import CompanyBriefService, payload_terms
from app.services.relevance import tender_profile_text
from app.services.similarity import (
    AI_STATE_HIDDEN,
    AI_STATE_PARKED,
    AI_STATE_PENDING,
    judgment_payload,
)
from app.services.tender_service import TenderService

TAB_REJECTED_RULES = "rejected_rules"
TAB_REJECTED_AI = "rejected_ai"
TAB_PENDING = "pending"
TABS = (TAB_REJECTED_RULES, TAB_REJECTED_AI, TAB_PENDING)

#: A safety valve for the internal tool. The honest pool is the prefiltered
#: corpus; this only stops a malformed request from scanning everything.
MAX_POOL = 2000


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


class ReviewService:
    def __init__(
        self, session: Session, *, settings: Settings | None = None
    ) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.tenders = TenderService(session, settings=self.settings)
        self.briefs = CompanyBriefService(session)
        self.similarity = SimilarityRepository(session)
        self.verdicts = VerdictRepository(session)
        self.audit = AuditRepository(session)

    # ------------------------------------------------------------------- read
    def _pool(self, company, tab: str) -> list[tuple[Tender, Any]]:
        closing_after = utcnow()
        if tab == TAB_REJECTED_RULES:
            # Only rows that mention one of the company's own words: an
            # unrelated notice is not a rule rejection, it was never a
            # candidate.
            patterns = self.tenders.prefilter_patterns(company)
            rows = self.tenders.tenders.list_for_company(
                company.id,
                closing_after=closing_after,
                match_patterns=patterns,
                limit=MAX_POOL,
            )
        else:
            rows = self.tenders.tenders.list_for_company(
                company.id,
                closing_after=closing_after,
                limit=MAX_POOL,
            )
            # The gate's own answer narrows the pool before the expensive
            # per-row classification. A stale cache row can only add a row to
            # the pool; the state filter below still decides.
            cached = self.verdicts.get_many(
                company.id, [tender.id for tender, _link in rows]
            )
            if cached:
                visible = {
                    tender_id
                    for tender_id, row in cached.items()
                    if row.bucket in ("strong", "possible")
                }
                rows = [
                    (tender, link)
                    for tender, link in rows
                    if tender.id in visible
                ]
        return [
            (tender, link)
            for tender, link in rows
            if tender.cycle_state == "active"
        ]

    def list(
        self,
        company,
        *,
        tab: str = TAB_REJECTED_RULES,
        limit: int = 25,
        offset: int = 0,
    ) -> dict[str, Any]:
        if tab not in TABS:
            raise BadRequest(
                "Unknown review tab. Use rejected_rules, rejected_ai or pending."
            )
        names = self.tenders.capability_names(company)
        cards: list[dict[str, Any]] = []
        counts = {name: 0 for name in TABS}
        for tender, link in self._pool(company, tab):
            verdict = self.tenders.verdict_for(company, tender)
            state = str(verdict.get("ai_state") or AI_STATE_PENDING)
            rules_bucket = verdict.get("rules_bucket") or verdict.get("bucket")
            if rules_bucket == "hidden":
                bucket_tab = TAB_REJECTED_RULES
            elif state == AI_STATE_HIDDEN:
                bucket_tab = TAB_REJECTED_AI
            elif state in (AI_STATE_PENDING, AI_STATE_PARKED):
                bucket_tab = TAB_PENDING
            else:
                bucket_tab = None
            if bucket_tab is not None:
                counts[bucket_tab] += 1
            if bucket_tab != tab:
                continue
            judgment = self.similarity.get(
                company_id=company.id, tender_id=tender.id
            )
            matched = list(verdict.get("matched_terms") or [])
            cards.append(
                {
                    "id": str(tender.id),
                    "title": tender.work_title,
                    "work_type": tender.work_type,
                    "authority": tender.authority,
                    "reference": tender.reference,
                    "location": tender.location,
                    "closing_at": _iso(tender.closing_at),
                    "tier": verdict.get("tier"),
                    "rules_tier": verdict.get("rules_tier"),
                    "bucket": verdict.get("bucket"),
                    "rules_bucket": rules_bucket,
                    "score": verdict.get("score"),
                    "matched_terms": matched,
                    "reasons": verdict.get("reasons") or [],
                    "ai_state": state,
                    "similarity": (
                        judgment_payload(judgment, names, self.tenders.last_digest_signature)
                        if judgment is not None
                        else None
                    ),
                    "saved": bool(getattr(link, "saved_at", None)),
                    "bidding": bool(getattr(link, "bidding_at", None)),
                    "suggested_phrase": (
                        matched[0]
                        if matched
                        else (tender.work_type or tender.work_title or "")
                    ),
                }
            )
        cards.sort(
            key=lambda card: (card.get("rules_tier") or 7, card.get("closing_at") or "")
        )
        return {
            "tab": tab,
            "counts": counts,
            "items": cards[offset : offset + limit],
            "total": len(cards),
            "page": offset // limit + 1 if limit else 1,
            "pages": max(1, (len(cards) + max(limit, 1) - 1) // max(limit, 1)),
        }

    # ---------------------------------------------------------------- actions
    def mark_relevant(
        self,
        company,
        *,
        tender_id: uuid.UUID,
        phrase: str,
        actor_user_id: uuid.UUID,
        commit: bool = True,
    ) -> dict[str, Any]:
        """Add the missing phrase to the brief and keep this notice.

        The phrase must be one the notice actually uses. Adding an invented
        phrase would make the brief match notices the company never saw, which
        is worse than leaving the gap visible.
        """

        tender = self.session.get(Tender, tender_id)
        if tender is None or tender.deleted_at is not None:
            raise NotFound("Tender not found.")
        cleaned = (phrase or "").strip()
        if not cleaned:
            raise BadRequest(
                "Name the phrase in the notice that your brief is missing."
            )
        if not contains(tender_profile_text(tender), cleaned):
            raise BadRequest(
                f"'{cleaned}' does not appear in this notice's work "
                "description. Name the wording the notice actually uses."
            )
        brief = self.briefs.add_term(
            company,
            term=cleaned,
            role=ROLE_ADJACENT,
            actor_user_id=actor_user_id,
            commit=False,
        )
        # A dismissed row must come back: the human just said it is their work.
        self.tenders.company_tenders.upsert(
            company_id=company.id,
            tender_id=tender.id,
            values={"dismissed_at": None},
        )
        self.tenders.record_review_feedback(
            company_id=company.id,
            company=company,
            tender=tender,
            verdict="relevant",
            phrase=cleaned,
        )
        self.audit.log(
            company_id=company.id,
            actor_user_id=actor_user_id,
            action="review.marked_relevant",
            entity_type="tender",
            entity_id=tender.id,
            after={
                "phrase": cleaned,
                "brief_version": brief.version,
                "previous_state": "rejected",
            },
        )
        if commit:
            self.session.commit()
        else:
            self.session.flush()
        return {
            "tender_id": str(tender.id),
            "phrase": cleaned,
            "brief": CompanyBriefService.out(brief),
            "terms": payload_terms(brief.payload),
            "verdict": self.tenders.verdict_for(company, tender),
        }

    def mark_not_relevant(
        self,
        company,
        *,
        tender_id: uuid.UUID,
        actor_user_id: uuid.UUID,
        phrase: str | None = None,
        commit: bool = True,
    ) -> dict[str, Any]:
        """Confirm the rejection and record it as a negative decision.

        The dismissal and the feedback are the same two facts the list's "not
        relevant" button records; the optional phrase is kept on the decision so
        the digest can quote what the human was actually rejecting.
        """

        tender = self.session.get(Tender, tender_id)
        if tender is None or tender.deleted_at is not None:
            raise NotFound("Tender not found.")
        link = self.tenders.company_tenders.upsert(
            company_id=company.id,
            tender_id=tender.id,
            values={"dismissed_at": utcnow(), "saved_at": None},
        )
        self.tenders.record_review_feedback(
            company_id=company.id,
            company=company,
            tender=tender,
            verdict="not_relevant",
            phrase=phrase,
        )
        self.audit.log(
            company_id=company.id,
            actor_user_id=actor_user_id,
            action="review.marked_not_relevant",
            entity_type="tender",
            entity_id=tender.id,
            after={"phrase": phrase},
        )
        if commit:
            self.session.commit()
        else:
            self.session.flush()
        return {
            "tender_id": str(tender.id),
            "verdict": "not_relevant",
            "dismissed": bool(link.dismissed_at),
        }
