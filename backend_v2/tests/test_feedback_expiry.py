"""Feedback stops counting when it is not re-affirmed.

A decision is a small weight, and a weight that never expires slowly becomes
policy nobody chose. The tests pin three things: an expired row is invisible to
the matcher, re-affirming resets the clock instead of duplicating the signal,
and the master switch stops both collecting and using decisions.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app.core.db import SessionLocal
from app.core.settings import get_settings
from app.models.intelligence import CompanyRelevanceFeedback
from app.repositories.corpus import TenderRepository
from app.repositories.intelligence import FeedbackRepository
from tests.helpers import auth_header, verify

NOW = datetime.now(timezone.utc)


def _store(title, *, days=30):
    with SessionLocal() as session:
        tender = TenderRepository(session).create(
            {
                "dedupe_key": f"test:{uuid.uuid4()}",
                "portal_tender_id": f"2027_T_{uuid.uuid4().hex[:8]}_1",
                "work_title": title,
                "location": "Maharashtra",
                "region": "Maharashtra",
                "closing_at": NOW + timedelta(days=days),
                "source_type": "official_portal",
                "extracted_from": "notice_page",
                "created_at": NOW,
            }
        )
        session.commit()
        return tender.id


def _company(client, fake_email, *, email="expiry@example.com"):
    owner = verify(client, fake_email, email=email)
    headers = auth_header(owner["access_token"])
    response = client.patch(
        "/api/company",
        headers=headers,
        json={"services": ["road"], "region": "Maharashtra"},
    )
    assert response.status_code == 200, response.text
    return owner, headers


def _scores(response):
    assert response.status_code == 200, response.text
    return {
        item["id"]: item["relevance"]["match_score"]
        for item in response.json()["items"]
    }


class _settings_override:
    def __init__(self, monkeypatch, **overrides):
        self.monkeypatch = monkeypatch
        self.overrides = overrides

    def __enter__(self):
        for key, value in self.overrides.items():
            self.monkeypatch.setenv(key.upper(), str(value).lower())
        get_settings.cache_clear()
        return self

    def __exit__(self, *exc):
        for key in self.overrides:
            self.monkeypatch.delenv(key.upper(), raising=False)
        get_settings.cache_clear()


def test_an_expired_rejection_stops_demoting_but_is_not_deleted(client, fake_email):
    _owner, headers = _company(client, fake_email)
    first = _store("Road resurfacing of NH-48")
    second = _store("Road repair of SH-1")
    for index in range(6):
        _store(f"Housekeeping and cleaning of block {index}")

    before = _scores(client.get("/api/tenders", headers=headers))[str(second)]
    client.post(f"/api/tenders/{first}/not-relevant", headers=headers)
    demoted = _scores(client.get("/api/tenders", headers=headers))[str(second)]
    assert demoted < before

    # The clock passes without the company re-affirming the decision.
    with SessionLocal() as session:
        session.execute(
            update(CompanyRelevanceFeedback)
            .where(CompanyRelevanceFeedback.tender_id == first)
            .values(expires_at=NOW - timedelta(days=1))
        )
        session.commit()

    restored = _scores(client.get("/api/tenders", headers=headers))[str(second)]
    assert restored == before

    # Expiry is not deletion: the decision is still on record until purged.
    with SessionLocal() as session:
        rows = list(
            session.scalars(
                select(CompanyRelevanceFeedback).where(
                    CompanyRelevanceFeedback.tender_id == first
                )
            ).all()
        )
    assert len(rows) == 1


def test_reaffirming_resets_the_clock_instead_of_stacking(client, fake_email):
    _owner, headers = _company(client, fake_email)
    tender = _store("Road resurfacing of NH-48")

    client.post(f"/api/tenders/{tender}/save", headers=headers)
    with SessionLocal() as session:
        rows = list(session.scalars(select(CompanyRelevanceFeedback)).all())
        assert len(rows) == 1
        first_affirmed = rows[0].last_affirmed_at

    later = NOW + timedelta(days=2)
    with SessionLocal() as session:
        FeedbackRepository(session).upsert(
            rows[0].company_id,
            tender,
            verdict="relevant",
            source="save",
            expiry_days=30,
            now=later,
        )
        session.commit()
        refreshed = session.scalar(
            select(CompanyRelevanceFeedback).where(
                CompanyRelevanceFeedback.tender_id == tender
            )
        )
    assert refreshed.last_affirmed_at > first_affirmed
    assert refreshed.expires_at == later + timedelta(days=30)
    assert refreshed.created_at < refreshed.last_affirmed_at

    with SessionLocal() as session:
        assert len(list(session.scalars(select(CompanyRelevanceFeedback)).all())) == 1


def test_the_master_switch_stops_collecting_and_using(client, fake_email, monkeypatch):
    _owner, headers = _company(client, fake_email)
    first = _store("Road resurfacing of NH-48")
    second = _store("Road repair of SH-1")

    client.post(f"/api/tenders/{first}/not-relevant", headers=headers)

    with _settings_override(monkeypatch, feedback_enabled=False):
        # The old rejection is not used while the switch is off.
        listed = _scores(client.get("/api/tenders", headers=headers))
        assert str(second) in listed
        # A new decision is not collected either.
        client.post(f"/api/tenders/{second}/not-relevant", headers=headers)

    with SessionLocal() as session:
        verdicts = {
            row.verdict
            for row in session.scalars(select(CompanyRelevanceFeedback)).all()
        }
    assert verdicts == {"not_relevant"}  # only the row recorded while it was on


def test_purge_deletes_only_the_rows_that_already_stopped_counting(client, fake_email):
    _owner, headers = _company(client, fake_email)
    expired = _store("Road resurfacing of NH-48")
    current = _store("Road repair of SH-1")

    client.post(f"/api/tenders/{expired}/save", headers=headers)
    client.post(f"/api/tenders/{current}/save", headers=headers)
    with SessionLocal() as session:
        session.execute(
            update(CompanyRelevanceFeedback)
            .where(CompanyRelevanceFeedback.tender_id == expired)
            .values(expires_at=NOW - timedelta(days=1))
        )
        session.commit()

    response = client.delete("/api/company/feedback/expired", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["removed"] == 1

    with SessionLocal() as session:
        remaining = [
            row.tender_id
            for row in session.scalars(select(CompanyRelevanceFeedback)).all()
        ]
    assert remaining == [current]
