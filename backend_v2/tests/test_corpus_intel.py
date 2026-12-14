"""Corpus intelligence: one label per tender, one verdict per company.

The read path must stay deterministic and fast, so the expensive steps happen
here, in the background, and are stored with the hash of their inputs. These
tests cover the three pieces: the label, the verdict cache and the bounded AI
adjudication that is only ever allowed to answer "is this the company's work".
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import select

from app.core.db import SessionLocal
from app.discovery.classification import (
    CLASSIFIER_VERSION,
    classify_title,
    significant_words,
)
from app.discovery.intel import CorpusIntelligenceService
from app.discovery.relevance import RULES_VERSION
from app.models.corpus import Tender
from app.models.intelligence import (
    CompanyTenderVerdict,
    TenderClassification,
)
from app.models.understanding import TenderSimilarityJudgment
from app.repositories.corpus import TenderRepository
from app.repositories.identity import CompanyRepository
from app.repositories.intelligence import FeedbackRepository
from app.services.similarity import (
    AI_STATE_HIDDEN,
    AI_STATE_PENDING,
    ai_state_for,
)
from app.services.tender_service import TenderService

NOW = datetime(2026, 11, 16, 9, 0, tzinfo=timezone.utc)


# -- the label ------------------------------------------------------------


def test_the_label_is_read_from_the_title_not_a_trade_list():
    label = classify_title(
        "Construction of four lane road on NH-48 [NHAI/2027/1] [2027_NHAI_1_1]"
    )

    # The identifiers are stripped, the boilerplate words are dropped, and what
    # remains is the work the title actually names.
    assert label["primary_work_type"] == "construction"
    assert "n hai" not in " ".join(label["work_types"])
    assert "2027" not in " ".join(label["work_types"])
    assert "nhai" not in " ".join(label["work_types"])
    assert label["confidence"] > 0


def test_function_words_are_grammar_and_carry_no_work_meaning():
    words = significant_words("Supply of and installation of computers for the office")
    assert words == ["supply", "installation", "computers", "office"]


def test_an_empty_title_is_labelled_empty_not_guessed():
    label = classify_title("")
    assert label["work_types"] == []
    assert label["primary_work_type"] is None
    assert label["confidence"] == 0.0


# -- the stored label -----------------------------------------------------


def _store(title: str) -> uuid.UUID:
    with SessionLocal() as session:
        tender = TenderRepository(session).create(
            {
                "dedupe_key": f"test:{uuid.uuid4()}",
                "portal_tender_id": f"2027_T_{uuid.uuid4().hex[:8]}_1",
                "work_title": title,
                "location": "Maharashtra",
                "region": "Maharashtra",
                "closing_at": NOW + timedelta(days=30),
                "source_type": "official_portal",
                "extracted_from": "listing_table",
                "created_at": NOW,
            }
        )
        session.commit()
        return tender.id


def test_classification_is_written_once_and_reused():
    _store("Construction of four lane road on NH-48")
    _store("Housekeeping of a district hospital")

    with SessionLocal() as session:
        service = CorpusIntelligenceService(session)
        first = service.classify_pending(limit=50)
        second = service.classify_pending(limit=50)
        rows = session.scalars(select(TenderClassification)).all()

    assert first == 2
    # Stamped with the content hash and the rules version, so the second pass
    # has nothing to do.
    assert second == 0
    assert len(rows) == 2
    assert {row.rules_version for row in rows} == {CLASSIFIER_VERSION}
    assert all(row.input_hash for row in rows)


def test_a_changed_title_is_reclassified():
    tender_id = _store("Construction of four lane road")
    with SessionLocal() as session:
        CorpusIntelligenceService(session).classify_pending(limit=10)

    with SessionLocal() as session:
        tender = session.get(Tender, tender_id)
        tender.work_title = "Housekeeping of a district hospital"
        session.commit()

    with SessionLocal() as session:
        written = CorpusIntelligenceService(session).classify_pending(limit=10)

    assert written == 1


# -- the per-company verdict ----------------------------------------------


def _company(session, *, services=("road",), keywords=()):
    return CompanyRepository(session).create(
        name=f"Co {uuid.uuid4().hex[:6]}",
        services=list(services),
        sectors=[],
        keywords=list(keywords),
        region="Maharashtra",
    )


def test_verdicts_are_stored_with_the_hash_of_their_inputs():
    _store("Road resurfacing of NH-48")
    with SessionLocal() as session:
        company = _company(session)
        service = CorpusIntelligenceService(session)
        written = service.refresh_verdicts(limit=50)
        again = service.refresh_verdicts(limit=50)
        rows = session.scalars(select(CompanyTenderVerdict)).all()

    assert written >= 1
    assert again == 0
    assert len(rows) == 1
    assert rows[0].bucket in {"strong", "possible", "hidden"}
    assert rows[0].rules_version == RULES_VERSION
    assert rows[0].source == "rules"


def test_feedback_invalidates_the_verdict():
    tender_id = _store("Road resurfacing of NH-48")
    with SessionLocal() as session:
        company = _company(session)
        CorpusIntelligenceService(session).refresh_verdicts(limit=50)
        FeedbackRepository(session).upsert(
            company.id, tender_id, verdict="not_relevant", matched_terms=["road"]
        )
        session.commit()

    with SessionLocal() as session:
        written = CorpusIntelligenceService(session).refresh_verdicts(limit=50)

    assert written >= 1


def test_the_list_reads_the_stored_verdict_instead_of_recomputing():
    _store("Road resurfacing of NH-48")
    with SessionLocal() as session:
        company = _company(session, services=["road"])
        CorpusIntelligenceService(session).refresh_verdicts(limit=50)
        session.commit()
        company_id = company.id

    # A stored model-sourced verdict is what the list reads. A fresh rules pass
    # would stamp source="rules"; seeing "model" proves the cache was used.
    with SessionLocal() as session:
        verdict = session.scalars(select(CompanyTenderVerdict)).first()
        verdict.source = "model"
        verdict.reasons = ["The model judged this work relevant."]
        session.commit()

    with SessionLocal() as session:
        company = CompanyRepository(session).get(company_id)
        service = TenderService(session)
        rows, total = service.list(company=company)

    assert total == 1
    assert service.last_verdicts[rows[0].id]["source"] == "model"
    # The stored reason survives, and the read path adds the AI state's own
    # sentence ("not checked yet") rather than rewriting the stored one.
    assert (
        "The model judged this work relevant."
        in service.last_verdicts[rows[0].id]["reasons"]
    )
    assert service.last_verdicts[rows[0].id]["ai_state"] == "pending"


# -- the AI layer's states -------------------------------------------------


class JudgmentProvider:
    """Answers the similarity prompt with one fixed answer per tender."""

    configured = True

    def __init__(
        self, answer: str, *, evidence: str = "", match_type: str = "no_evidence"
    ) -> None:
        self.answer = answer
        self.evidence = evidence
        self.match_type = match_type

    def complete_json(self, *, system: str, user: str) -> dict:
        ids = re.findall(r"tender_id: ([0-9a-f-]{36})", user)
        return {
            "judgments": [
                {
                    "tender_id": identifier,
                    "title": "test",
                    "answer": self.answer,
                    "tender_evidence": self.evidence,
                    "company_evidence": "",
                    "match_type": self.match_type,
                    "reason": "test",
                }
                for identifier in ids
            ]
        }


def _force_possible(tender_id) -> None:
    """Put one verdict in Pile A so the AI pass has a reason to look at it."""

    with SessionLocal() as session:
        verdict = session.scalars(
            select(CompanyTenderVerdict).where(
                CompanyTenderVerdict.tender_id == tender_id
            )
        ).one()
        verdict.bucket = "possible"
        verdict.tier = 6
        verdict.source = "rules"
        session.commit()


def _verdict_dict(row) -> dict:
    return {
        "bucket": row.bucket,
        "tier": row.tier,
        "score": float(row.score),
        "matched_terms": list(row.matched_terms or []),
        "reasons": list(row.reasons or []),
    }


def test_a_model_no_is_stored_as_a_judgment_and_hides_the_rule_visible_row():
    tender_id = _store("Housekeeping of a district hospital")
    with SessionLocal() as session:
        _company(session, services=["road"])
        CorpusIntelligenceService(session).classify_pending(limit=50)
        CorpusIntelligenceService(session).refresh_verdicts(limit=50)
    _force_possible(tender_id)

    with SessionLocal() as session:
        metrics = CorpusIntelligenceService(session).adjudicate_candidates(
            JudgmentProvider("no"), limit=10, batch_size=10, max_batches=1
        )

    assert metrics == {
        "judged": 1,
        "yes": 0,
        "no": 1,
        "unsure": 0,
        "batches": 1,
    }
    with SessionLocal() as session:
        judgment = session.scalars(
            select(TenderSimilarityJudgment).where(
                TenderSimilarityJudgment.tender_id == tender_id
            )
        ).one()
        verdict = session.scalars(
            select(CompanyTenderVerdict).where(
                CompanyTenderVerdict.tender_id == tender_id
            )
        ).one()
        assert judgment.answer == "no"
        # The rules verdict is untouched: the judgment is a separate signal and
        # the read path, not the writer, decides visibility.
        assert verdict.bucket == "possible"
        assert ai_state_for(_verdict_dict(verdict), judgment) == AI_STATE_HIDDEN


def test_a_rules_hidden_row_is_not_spent_on_until_a_human_asks():
    _store("Housekeeping of a district hospital")
    with SessionLocal() as session:
        _company(session, services=["road"])
        CorpusIntelligenceService(session).classify_pending(limit=50)
        CorpusIntelligenceService(session).refresh_verdicts(limit=50)

    with SessionLocal() as session:
        metrics = CorpusIntelligenceService(session).adjudicate_candidates(
            JudgmentProvider("no"), limit=10, batch_size=10, max_batches=1
        )

    # Pile B: the rules already said hidden, so no tokens are spent on it.
    assert metrics["judged"] == 0
    assert metrics["batches"] == 0


def test_an_unanchored_yes_is_stored_unsure_and_does_not_promote_the_row():
    tender_id = _store("Road resurfacing of NH-48")
    with SessionLocal() as session:
        _company(session, services=["road"])
        CorpusIntelligenceService(session).classify_pending(limit=50)
        CorpusIntelligenceService(session).refresh_verdicts(limit=50)

    provider = JudgmentProvider(
        "yes", evidence="bridge construction", match_type="exact_core"
    )
    with SessionLocal() as session:
        metrics = CorpusIntelligenceService(session).adjudicate_candidates(
            provider, limit=10, batch_size=10, max_batches=1
        )

    assert metrics["judged"] == 1
    assert metrics["unsure"] == 1
    with SessionLocal() as session:
        judgment = session.scalars(
            select(TenderSimilarityJudgment).where(
                TenderSimilarityJudgment.tender_id == tender_id
            )
        ).one()
        verdict = session.scalars(
            select(CompanyTenderVerdict).where(
                CompanyTenderVerdict.tender_id == tender_id
            )
        ).one()
        assert judgment.answer == "unsure"
        assert judgment.needs_confirmation is True
        assert ai_state_for(_verdict_dict(verdict), judgment) == AI_STATE_PENDING


class CandidateProvider:
    """Answers the similarity prompt, not the legacy adjudication prompt."""

    configured = True

    def complete_json(self, *, system: str, user: str) -> dict:
        ids = re.findall(r"tender_id: ([0-9a-f-]{36})", user)
        return {
            "judgments": [
                {
                    "tender_id": tender_id,
                    "title": "Road resurfacing of NH-48",
                    "answer": "not_sure",
                    "tender_evidence": "",
                    "company_evidence": "",
                    "match_type": "no_evidence",
                    "reason": "test",
                }
                for tender_id in ids
            ]
        }


def test_all_tier_adjudication_judges_a_visible_rules_row():
    tender_id = _store("Road resurfacing of NH-48")
    with SessionLocal() as session:
        company = _company(session, services=["road"])
        CorpusIntelligenceService(session).classify_pending(limit=50)
        CorpusIntelligenceService(session).refresh_verdicts(limit=50)
        verdict = session.scalars(
            select(CompanyTenderVerdict).where(
                CompanyTenderVerdict.company_id == company.id
            )
        ).one()
        assert verdict.tier == 4
        assert verdict.bucket == "possible"

    with SessionLocal() as session:
        metrics = CorpusIntelligenceService(session).adjudicate_candidates(
            CandidateProvider(), limit=10, batch_size=10, max_batches=1
        )

    # The new pass is not limited to the ambiguous residue: a tier-3 row is
    # shown to the model too, without the tier in the prompt.
    assert metrics["judged"] == 1
    with SessionLocal() as session:
        judgment = session.scalars(
            select(TenderSimilarityJudgment).where(
                TenderSimilarityJudgment.tender_id == tender_id
            )
        ).one()
    assert judgment.answer == "unsure"
    assert judgment.match_type == "no_evidence"
    assert judgment.evidence_rank == 6

def test_the_classification_job_reports_the_counts_the_service_returns(monkeypatch):
    """The note must be built from keys the service actually returns.

    ``adjudicate_candidates`` answers ``judged/yes/no/unsure/batches``; a note
    that reads a key the service never sends fails the whole job *after* the
    work is done, which is how a working classify pass showed up as ``failed``.
    """

    from app.discovery import handlers

    class FakeProvider:
        configured = True

    class FakeService:
        def __init__(self, session, settings) -> None:
            pass

        def run(self, *, limit, provider):
            assert provider is not None
            return {
                "classified": 10,
                "verdicts": 4,
                "judged": 3,
                "yes": 1,
                "no": 2,
                "unsure": 0,
                "batches": 1,
            }

    monkeypatch.setattr(handlers, "CorpusIntelligenceService", FakeService)
    monkeypatch.setattr(
        "app.integrations.ai.build_ai_provider", lambda settings: FakeProvider()
    )

    result = handlers.handle_classify_corpus(SimpleNamespace(payload={}))

    assert result.state == "done"
    assert result.metrics["no"] == 2
    assert "demoted" in (result.notes or "")
    assert "hidden and the rest" not in (result.notes or "")
