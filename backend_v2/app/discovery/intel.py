"""Fill the corpus intelligence tables in the background.

The read path never classifies a whole corpus and never calls a model. It
reads what this service has already stored: a tender's work type (global) and
a company's verdict on it (per company). When a stored row is missing or stale
the read path classifies that page itself with the same functions, so the
lister is always correct, only slower on a cold corpus.

This service exists so the warm path is the normal one:

1. classify every tender that has no current classification (rules only);
2. compute every active company's verdict on the recent corpus;
3. optionally ask the model about the ambiguous residue, one bounded batch at
   a time, and store its answers as model-sourced verdicts.

Each step is idempotent and commits as it goes, so a cancelled job leaves the
tables consistent and the next run continues from what is still stale.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.settings import Settings, get_settings
from app.core.time import utcnow
from app.discovery import classification
from app.discovery.relevance import (
    RULES_VERSION,
    classify,
    profile_signature,
    understanding_terms_from_rows,
)
from app.models.corpus import Tender
from app.models.identity import Company
from app.models.intelligence import CompanyTenderVerdict
from app.repositories.intelligence import (
    ClassificationRepository,
    FeedbackRepository,
    VerdictRepository,
    stable_hash,
    tender_content_hash,
    verdict_input_hash,
)
from app.repositories.understanding import CompanyUnderstandingRepository
from app.services.company_brief import CompanyBriefService, payload_terms
from app.services.relevance import company_profile_terms


class CorpusIntelligenceService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.classifications = ClassificationRepository(session)
        self.verdicts = VerdictRepository(session)
        self.feedback = FeedbackRepository(session)

    # -- step 1: company-independent labels -------------------------------

    def classify_pending(self, *, limit: int = 500) -> int:
        tenders = list(
            self.session.scalars(
                select(Tender)
                .where(
                    Tender.deleted_at.is_(None),
                    Tender.merged_into_tender_id.is_(None),
                )
                .order_by(Tender.created_at.desc())
                .limit(limit)
            ).all()
        )
        if not tenders:
            return 0
        existing = self.classifications.get_many([tender.id for tender in tenders])
        written = 0
        for tender in tenders:
            digest = classification.content_hash(tender)
            current = existing.get(tender.id)
            if (
                current is not None
                and current.input_hash == digest
                and current.rules_version == classification.CLASSIFIER_VERSION
            ):
                continue
            label = classification.classify_title(tender.work_title)
            self.classifications.upsert(
                tender.id,
                primary_work_type=label["primary_work_type"],
                work_types=label["work_types"],
                confidence=label["confidence"],
                method="rules",
                rules_version=classification.CLASSIFIER_VERSION,
                input_hash=digest,
                reason=label["reason"],
            )
            written += 1
        self.session.commit()
        return written

    # -- step 2: per-company verdicts -------------------------------------

    def refresh_verdicts(self, *, limit: int = 500) -> int:
        companies = list(
            self.session.scalars(
                select(Company).where(Company.is_active.is_(True))
            ).all()
        )
        if not companies:
            return 0
        tenders = list(
            self.session.scalars(
                select(Tender)
                .where(
                    Tender.deleted_at.is_(None),
                    Tender.merged_into_tender_id.is_(None),
                )
                .order_by(Tender.created_at.desc())
                .limit(limit)
            ).all()
        )
        if not tenders:
            return 0
        understanding = CompanyUnderstandingRepository(self.session)
        briefs = CompanyBriefService(self.session)
        written = 0
        for company in companies:
            understanding_terms = understanding_terms_from_rows(
                understanding.confirmed_capabilities(company.id),
                understanding.confirmed_experiences(company.id),
            )
            brief_payload = briefs.current_payload(company.id)
            if brief_payload is None:
                brief_payload = briefs.derive_payload(company)
            brief_terms = payload_terms(brief_payload)
            terms = company_profile_terms(
                company,
                understanding_terms=understanding_terms,
                brief_terms=brief_terms,
            )
            if not terms:
                continue
            negative = self.feedback.negative_work_types(company.id)
            profile_hash = stable_hash(
                profile_signature(
                    company,
                    understanding_terms=understanding_terms,
                    brief_terms=brief_terms,
                )
            )
            feedback_hash = stable_hash(
                [
                    (str(item.tender_id), item.verdict)
                    for item in self.feedback.list_for_company(company.id)
                ]
            )
            cached = self.verdicts.get_many(
                company.id, [tender.id for tender in tenders]
            )
            for tender in tenders:
                key = verdict_input_hash(
                    profile_hash=profile_hash,
                    tender_content_hash=tender_content_hash(tender),
                    feedback_hash=feedback_hash,
                    rules_version=RULES_VERSION,
                )
                current = cached.get(tender.id)
                if (
                    current is not None
                    and current.input_hash == key
                    and current.rules_version == RULES_VERSION
                ):
                    continue
                verdict = classify(
                    company,
                    tender,
                    negative=negative,
                    understanding_terms=understanding_terms,
                    brief_terms=brief_terms,
                )
                self.verdicts.upsert(
                    company.id,
                    tender.id,
                    bucket=verdict["bucket"],
                    tier=verdict["tier"],
                    score=verdict["score"],
                    matched_terms=verdict["matched_terms"],
                    reasons=verdict["reasons"],
                    source="rules",
                    input_hash=key,
                    rules_version=RULES_VERSION,
                )
                written += 1
        self.session.commit()
        return written

    # -- step 3: adjudicate the ambiguous residue --------------------------

    def adjudicate_possible(
        self, provider, *, limit: int = 200, batch_size: int | None = None,
        max_batches: int | None = None,
    ) -> dict[str, int]:
        """Deprecated alias for :meth:`adjudicate_candidates`.

        The old pass wrote a model-sourced verdict that demoted a "no" to the
        bottom of the visible list, which contradicted the newer rule that a
        current, unambiguous model "no" hides the row (unless it contradicts a
        whole core phrase, which parks it for a human). Two AI paths that
        disagree are a trap, so the name survives for callers and the behaviour
        is the candidate pass.
        """

        return self.adjudicate_candidates(
            provider, limit=limit, batch_size=batch_size, max_batches=max_batches
        )

    # -- step 3b: judge every visible tier ---------------------------------

    def adjudicate_candidates(
        self,
        provider,
        *,
        limit: int = 200,
        batch_size: int | None = None,
        max_batches: int | None = None,
    ) -> dict[str, int]:
        """Ask the model about every candidate, not only the ambiguous residue.

        The model never sees the rules tier. It receives the company brief and
        exact evidence lines from both sides, and its answer is stored on the
        judgment row. The rules verdict stays rules-only; the read path applies
        the evidence-aware adjustment afterwards.

        The pass is bounded by ``batch_size * max_batches`` candidates per
        invocation so a cold corpus cannot turn one job into an unbounded model
        bill. A later run continues from what is still stale because the input
        hash includes the brief signature.
        """

        size = max(batch_size or self.settings.similarity_batch_size, 1)
        batches = (
            max_batches
            if max_batches is not None
            else self.settings.classification_max_batches
        )
        if (
            provider is None
            or not getattr(provider, "configured", False)
            or batches == 0
        ):
            return {"judged": 0, "yes": 0, "no": 0, "unsure": 0, "batches": 0}

        # Imported lazily: the base install must not need the AI stack just to
        # import the discovery package.
        from app.services.similarity import TenderSimilarityService

        companies = list(
            self.session.scalars(
                select(Company).where(Company.is_active.is_(True))
            ).all()
        )
        service = TenderSimilarityService(
            self.session, ai=provider, settings=self.settings
        )
        briefs = CompanyBriefService(self.session)
        judged = yes = no = unsure = used = 0
        ceiling = size * max(int(batches), 1)

        for company in companies:
            brief_payload = briefs.current_payload(company.id)
            if brief_payload is None:
                brief_payload = briefs.derive_payload(company)
            terms = payload_terms(brief_payload)
            if not any(terms.values()):
                continue
            # The per-tender scoped digest signature is computed inside
            # ``judge_many`` from the decisions the notice actually references;
            # passing ``None`` asks for that scoping rather than one global
            # signature that would re-open every answer on one decision.
            digest_signature = None if self.settings.feedback_enabled else ""
            rows = list(
                self.session.scalars(
                    select(Tender)
                    .join(
                        CompanyTenderVerdict,
                        CompanyTenderVerdict.tender_id == Tender.id,
                    )
                    .where(
                        CompanyTenderVerdict.company_id == company.id,
                        # Pile A: the rows the gate shows but is not sure about.
                        # A tier-1/2 row is a whole core phrase, so asking would
                        # spend tokens to agree; a rules-hidden (tier 7) row is
                        # Pile B and is judged only when a human asks.
                        CompanyTenderVerdict.bucket.in_(("possible", "strong")),
                        CompanyTenderVerdict.tier >= 3,
                        CompanyTenderVerdict.tier <= 6,
                        Tender.deleted_at.is_(None),
                        Tender.merged_into_tender_id.is_(None),
                        Tender.cycle_state == "active",
                        # Only an open notice can be visible, so only an open
                        # notice is worth a token. A closed row is hidden by the
                        # deadline filter whatever the answer would be.
                        or_(
                            Tender.closing_at.is_(None),
                            Tender.closing_at > utcnow(),
                        ),
                    )
                    .order_by(Tender.created_at.desc())
                    .limit(min(max(int(limit), 1), ceiling))
                ).all()
            )
            if not rows:
                continue
            for start in range(0, len(rows), size):
                if used >= batches:
                    break
                chunk = rows[start : start + size]
                run_metrics: dict[str, Any] = {}
                try:
                    result = service.judge_many(
                        company=company,
                        tenders=chunk,
                        force=False,
                        digest_signature=digest_signature,
                        metrics=run_metrics,
                    )
                except Exception:
                    # One company's missing key or malformed profile must not
                    # stop the other companies. The job result says what ran.
                    continue
                used += 1
                fresh = set(run_metrics.get("judged_ids") or [])
                for tender_id, judgment in result.items():
                    if str(tender_id) not in fresh:
                        # A cached answer is still a result, but it is not work
                        # this run did, so the metrics must not claim it.
                        continue
                    judged += 1
                    answer = str(judgment.get("answer") or "")
                    if answer == "yes":
                        yes += 1
                    elif answer == "no":
                        no += 1
                    else:
                        unsure += 1

        return {
            "judged": judged,
            "yes": yes,
            "no": no,
            "unsure": unsure,
            "batches": used,
        }

    # -- the whole pass ----------------------------------------------------

    def run(self, *, limit: int = 500, provider=None) -> dict[str, Any]:
        classified = self.classify_pending(limit=limit)
        verdicts = self.refresh_verdicts(limit=limit)
        adjudicated = self.adjudicate_candidates(provider)
        return {
            "classified": classified,
            "verdicts": verdicts,
            **adjudicated,
        }

