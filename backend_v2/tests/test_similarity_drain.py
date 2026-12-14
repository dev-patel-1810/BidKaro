"""The automatic AI review drains the queue and the page patches in place.

The read path never calls a model. The drain is a durable job that finds the
rows whose answer is missing or stale, judges them in bounded batches, and
records what is left. These tests pin three boundaries:

* a visible ambiguous row is judged and the answer is stored;
* a current ``unsure`` is an answer, not a missing one, so it is not re-asked;
* the change feed reports the row the answer moved, so the page can patch it
  instead of reloading the list.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.core.db import SessionLocal
from app.discovery.intel import CorpusIntelligenceService
from app.models.corpus import Tender
from app.models.identity import Company
from app.models.intelligence import CompanyTenderVerdict
from app.models.understanding import TenderSimilarityJudgment
from app.repositories.assessment import CompanyTenderRepository
from app.repositories.corpus import TenderRepository
from app.repositories.identity import CompanyRepository
from app.services.similarity_drain import SimilarityDrainService
from app.services.tender_service import TenderService
from tests.helpers import auth_header, verify

NOW = datetime(2026, 11, 16, 9, 0, tzinfo=timezone.utc)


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


def _company(session, *, services=("road",)):
    return CompanyRepository(session).create(
        name=f"Co {uuid.uuid4().hex[:6]}",
        services=list(services),
        sectors=[],
        keywords=[],
        region="Maharashtra",
    )


def _force_possible(tender_id) -> None:
    """Put the stored verdict in Pile A (tier 6, possible)."""

    with SessionLocal() as session:
        verdict = session.scalars(
            select(CompanyTenderVerdict).where(
                CompanyTenderVerdict.tender_id == tender_id
            )
        ).one()
        verdict.bucket = "possible"
        verdict.tier = 6
        session.commit()


class RecordingProvider:
    """Answer the similarity prompt with one fixed answer per tender."""

    configured = True

    def __init__(self, answer: str, *, evidence: str = "", company_evidence: str = ""):
        self.answer = answer
        self.evidence = evidence
        self.company_evidence = company_evidence
        self.calls = 0

    def complete_json(self, *, system: str, user: str) -> dict:
        self.calls += 1
        ids = re.findall(r"tender_id: ([0-9a-f-]{36})", user)
        return {
            "judgments": [
                {
                    "tender_id": identifier,
                    "title": "test",
                    "answer": self.answer,
                    "tender_evidence": self.evidence,
                    "company_evidence": self.company_evidence,
                    "reason": "test",
                }
                for identifier in ids
            ]
        }


def _prepared(answer: str, *, evidence: str = "", company_evidence: str = ""):
    tender_id = _store("Road resurfacing of NH-48")
    with SessionLocal() as session:
        company = _company(session)
        CorpusIntelligenceService(session).classify_pending(limit=50)
        CorpusIntelligenceService(session).refresh_verdicts(limit=50)
        company_id = company.id
    _force_possible(tender_id)
    return company_id, tender_id


def test_the_drain_judges_a_visible_ambiguous_row():
    company_id, tender_id = _prepared("no")
    provider = RecordingProvider("no")

    metrics = SimilarityDrainService(ai=provider).drain(interval=0, max_batches=1)

    assert metrics["judged"] == 1
    assert provider.calls == 1
    with SessionLocal() as session:
        judgment = session.scalars(
            select(TenderSimilarityJudgment).where(
                TenderSimilarityJudgment.company_id == company_id,
                TenderSimilarityJudgment.tender_id == tender_id,
            )
        ).one()
        assert judgment.answer == "no"
        # The rules verdict is never rewritten by an AI answer.
        verdict = session.scalars(
            select(CompanyTenderVerdict).where(
                CompanyTenderVerdict.company_id == company_id,
                CompanyTenderVerdict.tender_id == tender_id,
            )
        ).one()
        assert verdict.bucket == "possible"
        assert verdict.tier == 6


def test_a_current_unsure_is_not_asked_again():
    company_id, _tender_id = _prepared("not_sure")
    first = RecordingProvider("not_sure")
    SimilarityDrainService(ai=first).drain(interval=0, max_batches=1)

    second = RecordingProvider("not_sure")
    metrics = SimilarityDrainService(ai=second).drain(interval=0, max_batches=1)

    assert first.calls == 1
    assert second.calls == 0
    assert metrics["total"] == 0
    # A settled "could not tell" is an answer, not a queue item: it is counted
    # apart so the page never says a check is coming that is not.
    counts = SimilarityDrainService().progress(company_id)["counts"]
    assert counts["unsure"] == 1
    assert counts["pending"] == 0


def _rules_decided_tender() -> uuid.UUID:
    """A row the rules already settled: both declared words are present."""

    tender_id = _store("Road resurfacing of NH-48")
    with SessionLocal() as session:
        _company(session, services=("road", "resurfacing"))
        CorpusIntelligenceService(session).classify_pending(limit=50)
        CorpusIntelligenceService(session).refresh_verdicts(limit=50)
    return tender_id


def test_a_row_the_rules_already_decided_is_not_sent_to_the_model():
    # Both declared words are present ("road" and "resurfacing"), so the
    # deterministic gate has two independent signals and settles the row. A
    # model call could only agree or contradict the profile it was given.
    _rules_decided_tender()
    provider = RecordingProvider("no")

    metrics = SimilarityDrainService(ai=provider).drain(interval=0, max_batches=1)

    assert metrics["total"] == 0
    assert provider.calls == 0


def test_a_saved_row_is_not_sent_to_the_model():
    company_id, tender_id = _prepared("no")
    with SessionLocal() as session:
        CompanyTenderRepository(session).upsert(
            company_id=company_id,
            tender_id=tender_id,
            values={"saved_at": NOW},
        )
        session.commit()
    provider = RecordingProvider("no")

    metrics = SimilarityDrainService(ai=provider).drain(interval=0, max_batches=1)

    # A save is a human decision; a fresh opinion is requested on demand, not
    # bought again in the background.
    assert metrics["total"] == 0
    assert provider.calls == 0


def test_the_drain_records_its_progress_per_company():
    company_id, _tender_id = _prepared("no")

    SimilarityDrainService(ai=RecordingProvider("no")).drain(
        interval=0, max_batches=1
    )

    progress = SimilarityDrainService().progress(company_id)
    assert progress["state"] == "done"
    assert progress["judged"] == 1
    assert progress["remaining"] == 0
    assert progress["counts"]["hidden"] == 1


def test_the_change_feed_reports_a_hidden_card():
    company_id, tender_id = _prepared("no")
    SimilarityDrainService(ai=RecordingProvider("no")).drain(
        interval=0, max_batches=1
    )

    with SessionLocal() as session:
        company = CompanyRepository(session).get(company_id)
        result = TenderService(session).updates(
            company,
            since=NOW - timedelta(minutes=5),
            limit=50,
        )

    assert result["cursor"] is not None
    row = next(item for item in result["rows"] if item[0].id == tender_id)
    tender, _link, visible = row
    assert tender.id == tender_id
    # A current "no" takes the row out of the default view.
    assert visible is False


def test_the_change_feed_reports_a_kept_card_with_its_new_fit():
    company_id, tender_id = _prepared(
        "yes",
        evidence="Road resurfacing of NH-48",
        company_evidence="road",
    )
    SimilarityDrainService(
        ai=RecordingProvider(
            "yes",
            evidence="Road resurfacing of NH-48",
            company_evidence="road",
        )
    ).drain(interval=0, max_batches=1)

    with SessionLocal() as session:
        company = CompanyRepository(session).get(company_id)
        service = TenderService(session)
        result = service.updates(
            company,
            since=NOW - timedelta(minutes=5),
            limit=50,
        )
        row = next(item for item in result["rows"] if item[0].id == tender_id)
        _tender, _link, visible = row
        verdict = service.last_verdicts[tender_id]

    assert visible is True
    assert verdict["ai_state"] == "kept"
    assert verdict["tier"] <= 4


# -- the HTTP surface ------------------------------------------------------


def _api_company(client, fake_email):
    owner = verify(client, fake_email, email="updates@example.com")
    headers = auth_header(owner["access_token"])
    profile = client.patch(
        "/api/company",
        headers=headers,
        json={"services": ["road"], "region": "Maharashtra"},
    )
    assert profile.status_code == 200, profile.text
    return headers


def _force_possible_for_company(company_id, tender_id) -> None:
    with SessionLocal() as session:
        CorpusIntelligenceService(session).refresh_verdicts(limit=50)
        verdict = session.scalars(
            select(CompanyTenderVerdict).where(
                CompanyTenderVerdict.company_id == company_id,
                CompanyTenderVerdict.tender_id == tender_id,
            )
        ).one()
        verdict.bucket = "possible"
        verdict.tier = 6
        session.commit()


def test_the_updates_route_removes_a_card_the_ai_hid(client, fake_email):
    headers = _api_company(client, fake_email)
    tender_id = _store("Road resurfacing of NH-48")
    with SessionLocal() as session:
        company = session.scalars(select(Company)).one()
        company_id = company.id
    _force_possible_for_company(company_id, tender_id)

    listed = client.get("/api/tenders?limit=10", headers=headers)
    assert listed.status_code == 200, listed.text
    cursor = listed.json()["server_time"]
    assert cursor
    assert [item["id"] for item in listed.json()["items"]] == [str(tender_id)]

    SimilarityDrainService(ai=RecordingProvider("no")).drain(
        interval=0, max_batches=1
    )

    updates = client.get(
        f"/api/tenders/updates?since={cursor}&limit=50", headers=headers
    )
    assert updates.status_code == 200, updates.text
    body = updates.json()
    assert str(tender_id) in body["removed"]
    assert body["cursor"]
    assert body["server_time"]


def test_the_review_status_route_reports_the_queue(client, fake_email):
    headers = _api_company(client, fake_email)
    tender_id = _store("Road resurfacing of NH-48")
    with SessionLocal() as session:
        company = session.scalars(select(Company)).one()
        company_id = company.id
    _force_possible_for_company(company_id, tender_id)
    SimilarityDrainService(ai=RecordingProvider("no")).drain(
        interval=0, max_batches=1
    )

    response = client.get("/api/discovery/review", headers=headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["enabled"] is True
    assert body["state"] == "done"
    assert body["counts"]["hidden"] == 1
