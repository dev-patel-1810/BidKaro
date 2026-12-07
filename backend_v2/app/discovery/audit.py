"""Read-only recall audit for the fit gate.

This module answers one question: *what did the gate actually do to this
corpus?* It never changes a verdict, never writes a row, and is deliberately
separate from the read path so it can be deleted without touching ranking.

It reports, in the order a tender moves through the funnel:

1. the open corpus;
2. what the SQL prefilter kept and what it dropped;
3. the gate's answer over the kept rows (strong / possible / hidden, by tier);
4. the verdict cache's state (valid, stale, missing);
5. the AI judgement's state (judged / unjudged / hidden-but-AI-yes);
6. what the brief's caps would drop (terms, projects, certifications);
7. what discovery saw and rejected before ranking ever ran.

Two of those are correctness proofs, not statistics:

* ``prefilter.lost`` — rows the prefilter excluded that the gate would have
  shown. Any value above zero is a deterministic false negative: a bug in the
  prefilter, never a tuning problem.
* ``ai.hidden_with_yes`` — rows the gate hid while a stored judgement says
  ``yes``. Any value above zero means the AI adjustment is not being applied.

The audit is intentionally exhaustive: it classifies every row rather than a
sample, so the counts are exact and no confidence interval is needed.
"""

from __future__ import annotations

import uuid
from collections import Counter
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.settings import get_settings
from app.core.time import utcnow
from app.discovery.relevance import (
    RULES_VERSION,
    classify,
    company_profile_dict,
    company_terms,
    prefilter_terms,
    profile_signature,
    understanding_terms_from_rows,
)
from app.discovery.roles import ROLE_ADJACENT, ROLE_CORE, is_bare_process_word
from app.discovery.work_text import canonical_term, normalize_text
from app.models.corpus import DiscoveryCandidate, Tender
from app.models.identity import Company
from app.repositories.corpus import TenderRepository, like_pattern
from app.repositories.intelligence import (
    FeedbackRepository,
    VerdictRepository,
    stable_hash,
    tender_content_hash,
    verdict_input_hash,
)
from app.repositories.understanding import (
    CompanyUnderstandingRepository,
    SimilarityRepository,
)
from app.services.company_brief import CompanyBriefService, payload_terms
from app.services.company_digest import DigestService
from app.services.similarity import (
    AI_STATE_HIDDEN,
    ai_state_for,
    judgment_is_current,
)


class RecallAudit:
    """One company's funnel over the whole corpus, computed, never cached."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.tenders = TenderRepository(session)
        self.briefs = CompanyBriefService(session)
        self.understanding = CompanyUnderstandingRepository(session)
        self.feedback = FeedbackRepository(session)
        self.verdicts = VerdictRepository(session)
        self.similarity = SimilarityRepository(session)
        self.settings = get_settings()

    # ------------------------------------------------------------------ inputs
    def _inputs(self, company: Company) -> dict[str, Any]:
        understanding_terms = understanding_terms_from_rows(
            self.understanding.confirmed_capabilities(company.id),
            self.understanding.confirmed_experiences(company.id),
        )
        stored = self.briefs.current_payload(company.id)
        payload = stored if stored is not None else self.briefs.derive_payload(company)
        brief_terms = payload_terms(payload)
        profile = company_profile_dict(
            company,
            understanding_terms=understanding_terms,
            brief_terms=brief_terms,
        )
        groups = company_terms(profile)
        terms = [
            *groups["core"],
            *groups["adjacent"],
            *groups["support"],
            *groups["generic"],
        ]
        patterns = list(
            dict.fromkeys(
                f"%{like_pattern(variant)[1:-1]}%"
                for variant in prefilter_terms(terms)
            )
        )
        return {
            "payload": payload,
            "stored": stored,
            "brief_terms": brief_terms,
            "understanding_terms": understanding_terms,
            "groups": groups,
            "patterns": patterns,
        }

    def _classify(self, company: Company, tender, inputs: dict[str, Any], negative):
        return classify(
            company,
            tender,
            negative=negative,
            understanding_terms=inputs["understanding_terms"],
            brief_terms=inputs["brief_terms"],
        )

    # --------------------------------------------------------------------- run
    def run(self, company: Company, *, examples: int = 15) -> dict[str, Any]:
        inputs = self._inputs(company)
        patterns = inputs["patterns"]
        if self.settings.feedback_enabled:
            negative = self.feedback.negative_work_types(company.id)
            feedback_rows = self.feedback.list_for_company(
                company.id, active_only=True
            )
            digest_service = DigestService(self.session)
        else:
            negative = {}
            feedback_rows = []
            digest_service = None
        human_relevant_ids = {
            row.tender_id for row in feedback_rows if row.verdict == "relevant"
        }
        now = utcnow()

        open_rows = self.tenders.list_for_company(
            company.id, closing_after=now, match_patterns=None
        )
        # Scoped, per notice: a decision about another kind of work must not
        # make this notice's stored answer look stale.
        digest_signatures = (
            digest_service.signatures(
                company.id, [tender for tender, _link in open_rows]
            )
            if digest_service is not None
            else {}
        )
        kept_rows = self.tenders.list_for_company(
            company.id, closing_after=now, match_patterns=patterns or None
        )
        kept_ids = {tender.id for tender, _link in kept_rows}
        dropped = [
            tender for tender, _link in open_rows if tender.id not in kept_ids
        ]

        by_tier: Counter[int] = Counter()
        buckets: Counter[str] = Counter()
        ai_states: Counter[str] = Counter()
        strong: list[dict[str, Any]] = []
        possible: list[dict[str, Any]] = []
        hidden: list[dict[str, Any]] = []
        hidden_ids: set[uuid.UUID] = set()
        hidden_by_ai: list[dict[str, Any]] = []
        ai_hidden_visible = 0
        judgments = self.similarity.get_many(
            company.id, [tender.id for tender, _link in open_rows]
        )
        current_judgments = {
            tender_id: judgment
            for tender_id, judgment in judgments.items()
            if judgment_is_current(
                judgment, digest_signatures.get(tender_id, "")
            )
        }

        for tender, _link in kept_rows:
            verdict = self._classify(company, tender, inputs, negative)
            tier = int(verdict.get("tier") or 7)
            by_tier[tier] += 1
            buckets[verdict["bucket"]] += 1
            judgment = judgments.get(tender.id)
            state = ai_state_for(
                verdict,
                judgment,
                digest_signatures.get(tender.id, ""),
                human_relevant=tender.id in human_relevant_ids,
            )
            ai_states[state] += 1
            card = {
                "tender_id": str(tender.id),
                "title": tender.work_title,
                "tier": tier,
                "score": verdict.get("score"),
                "matched_terms": verdict.get("matched_terms") or [],
                "ai_state": state,
            }
            if tier <= 3:
                strong.append(card)
            elif tier <= 6:
                possible.append(card)
            else:
                hidden.append(card)
                hidden_ids.add(tender.id)
            if state == AI_STATE_HIDDEN:
                hidden_by_ai.append(card)
                if verdict["bucket"] != "hidden":
                    ai_hidden_visible += 1

        # The prefilter proof: run the real gate over every row the prefilter
        # excluded. A row that passes is a deterministic false negative.
        lost: list[dict[str, Any]] = []
        for tender in dropped:
            verdict = self._classify(company, tender, inputs, negative)
            if verdict["bucket"] != "hidden":
                lost.append(
                    {
                        "tender_id": str(tender.id),
                        "title": tender.work_title,
                        "tier": verdict.get("tier"),
                        "matched_terms": verdict.get("matched_terms") or [],
                    }
                )

        # Verdict cache: a row is reusable only when both the input hash and the
        # rules version match. Anything else is recomputed on read, which is
        # honest but expensive, and is what this section measures.
        profile_hash = stable_hash(
            profile_signature(
                company,
                understanding_terms=inputs["understanding_terms"],
                brief_terms=inputs["brief_terms"],
            )
        )
        feedback_hash = stable_hash(
            [
                (str(item.tender_id), item.verdict)
                for item in self.feedback.list_for_company(company.id)
            ]
        )
        cached = self.verdicts.get_many(
            company.id, [tender.id for tender, _link in open_rows]
        )
        cache_valid = 0
        cache_stale = 0
        cache_missing = 0
        for tender, _link in open_rows:
            row = cached.get(tender.id)
            if row is None:
                cache_missing += 1
                continue
            key = verdict_input_hash(
                profile_hash=profile_hash,
                tender_content_hash=tender_content_hash(tender),
                feedback_hash=feedback_hash,
                rules_version=RULES_VERSION,
            )
            if row.input_hash == key and row.rules_version == RULES_VERSION:
                cache_valid += 1
            else:
                cache_stale += 1

        # AI judgement: a stored `yes` must be able to change the answer, so a
        # hidden row carrying one is proof that the adjustment did not run.
        hidden_with_yes = [
            {"tender_id": str(tender.id), "title": tender.work_title}
            for tender, _link in open_rows
            if tender.id in hidden_ids
            and tender.id in judgments
            and judgments[tender.id].answer == "yes"
            and judgment_is_current(
                judgments[tender.id], digest_signatures.get(tender.id, "")
            )
        ]

        current = self.briefs.current(company.id)

        return {
            "generated_at": now.isoformat(),
            "rules_version": RULES_VERSION,
            "company": {"id": str(company.id), "name": company.name},
            "brief": {
                "stored": current is not None,
                "version": getattr(current, "version", None),
                "rules_version": inputs["payload"].get("rules_version"),
                "counts": {
                    role: len(values) for role, values in inputs["brief_terms"].items()
                },
                "summary_chars": len(str(inputs["payload"].get("summary") or "")),
            },
            "funnel": {
                "corpus_total": int(
                    self.session.scalar(
                        select(func.count())
                        .select_from(Tender)
                        .where(
                            Tender.deleted_at.is_(None),
                            Tender.merged_into_tender_id.is_(None),
                        )
                    )
                    or 0
                ),
                "open": len(open_rows),
                "prefilter_kept": len(kept_rows),
                "prefilter_dropped": len(dropped),
                "gate_visible": buckets["strong"] + buckets["possible"],
                "strong": buckets["strong"],
                "possible": buckets["possible"],
                "hidden": buckets["hidden"],
                # What the AI layer left of the gate's visible set. The rules
                # count stays above so a rule change and an AI change can be
                # told apart.
                "visible_after_ai": (
                    buckets["strong"] + buckets["possible"] - ai_hidden_visible
                ),
                "by_tier": {str(tier): by_tier[tier] for tier in sorted(by_tier)},
            },
            "prefilter": {
                "excluded": len(dropped),
                "lost": len(lost),
                "examples": lost[:examples],
            },
            "cache": {
                "rows": len(cached),
                "valid": cache_valid,
                "stale": cache_stale,
                "missing": cache_missing,
            },
            "ai": {
                "judged": len(current_judgments),
                "unjudged": len(open_rows) - len(current_judgments),
                "states": {
                    state: ai_states[state]
                    for state in (
                        "not_needed",
                        "pending",
                        "kept",
                        "hidden",
                        "parked",
                    )
                },
                "hidden_with_yes": len(hidden_with_yes),
                "hidden_with_yes_examples": hidden_with_yes[:examples],
            },
            "truncation": self._truncation(company, inputs),
            "vocabulary": self._vocabulary(inputs),
            "discovery": self._discovery(),
            "samples": {
                "strong": strong[:examples],
                "possible": possible[:examples],
                "hidden": hidden[:examples],
            },
        }

    # ------------------------------------------------------------------ pieces
    def _truncation(
        self, company: Company, inputs: dict[str, Any]
    ) -> dict[str, Any]:
        """What the shipped caps drop, compared with the brief actually stored.

        ``source`` is the same assembly with the caps lifted, so the difference
        is exactly what a cap removed — not a second opinion about the brief.
        """

        source = self.briefs.derive_payload(
            company,
            limits={"terms": None, "projects": None, "certifications": None},
        )
        source_terms = payload_terms(source)
        stored_payload = inputs["stored"] or {}
        out: dict[str, Any] = {}
        for role in ("core", "adjacent", "support", "generic"):
            have = len(inputs["brief_terms"].get(role) or [])
            could = len(source_terms.get(role) or [])
            out[role] = {
                "brief": have,
                "source": could,
                "dropped": max(0, could - have),
            }
        for name in ("projects", "certifications"):
            have = len(stored_payload.get(name) or [])
            could = len(source.get(name) or [])
            out[name] = {
                "brief": have,
                "source": could,
                "dropped": max(0, could - have),
            }
        return out

    def _vocabulary(self, inputs: dict[str, Any]) -> dict[str, Any]:
        """Terms the read path refuses to use as work evidence.

        A brief written by an earlier version can hold a bare process verb in
        ``core_terms``. The read path demotes it to recall-only instead of
        ranking every notice that says "processing", and this section lists
        them so a human can fix the brief at its source.
        """

        demoted: list[dict[str, Any]] = []
        for role in (ROLE_CORE, ROLE_ADJACENT):
            for term in inputs["brief_terms"].get(role) or []:
                if is_bare_process_word(term):
                    demoted.append({"term": term, "role": role})
        duplicates: list[str] = []
        seen: dict[str, str] = {}
        for role in (ROLE_CORE, ROLE_ADJACENT):
            for term in inputs["brief_terms"].get(role) or []:
                key = canonical_term(term) or normalize_text(term)
                if not key:
                    continue
                if key in seen and seen[key] != term:
                    duplicates.append(f"{seen[key]} / {term}")
                else:
                    seen[key] = term
        return {
            "demoted_process_terms": demoted,
            "duplicate_spellings": duplicates,
        }

    def _discovery(self) -> dict[str, Any]:
        rows = self.session.execute(
            select(
                DiscoveryCandidate.kind,
                DiscoveryCandidate.outcome,
                DiscoveryCandidate.reason,
                func.count(DiscoveryCandidate.id),
            ).group_by(
                DiscoveryCandidate.kind,
                DiscoveryCandidate.outcome,
                DiscoveryCandidate.reason,
            )
        ).all()
        by_kind: Counter[str] = Counter()
        by_outcome: Counter[str] = Counter()
        reasons: list[dict[str, Any]] = []
        for kind, outcome, reason, count in rows:
            by_kind[str(kind)] += int(count)
            by_outcome[str(outcome)] += int(count)
            if outcome != "stored" and reason:
                reasons.append(
                    {
                        "kind": kind,
                        "outcome": outcome,
                        "reason": reason,
                        "count": int(count),
                    }
                )
        reasons.sort(key=lambda item: item["count"], reverse=True)
        return {
            "by_kind": dict(by_kind),
            "by_outcome": dict(by_outcome),
            "top_rejections": reasons[:20],
        }


def audit_company(session: Session, company: Company, **kwargs) -> dict[str, Any]:
    return RecallAudit(session).run(company, **kwargs)
