"""The AI budget is a hard ceiling that pauses instead of guessing.

Every model call costs money and the provider's quota is shared. These tests
pin the contract the queue and the page rely on:

* calls are counted per company and globally, over an hour and a local day;
* the effective allowance is the smaller of the two, and nothing rolls over;
* a spent allowance pauses the drain without a provider call;
* the review route reports what is left and which window paused it.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from app.core.db import SessionLocal
from app.core.settings import get_settings
from app.core.time import utcnow
from app.repositories.identity import CompanyRepository
from app.services.ai_budget import AIBudgetService
from app.services.similarity_drain import SimilarityDrainService
from tests.test_similarity_drain import RecordingProvider, _api_company, _prepared

NOW = datetime(2026, 12, 7, 10, 30, tzinfo=timezone.utc)


def _company() -> uuid.UUID:
    with SessionLocal() as session:
        company = CompanyRepository(session).create(
            name=f"Budget {uuid.uuid4().hex[:6]}",
            services=["road"],
            sectors=[],
            keywords=[],
            region="Maharashtra",
        )
        session.commit()
        return company.id


def _record(company_id, calls: int, *, at: datetime = NOW) -> None:
    with SessionLocal() as session:
        AIBudgetService(session).record(
            company_id, calls=calls, kind="test", now=at
        )


def test_a_company_is_paused_when_its_hourly_allowance_is_spent():
    company_id = _company()
    settings = get_settings()
    _record(company_id, settings.similarity_budget_hourly_calls)

    with SessionLocal() as session:
        status = AIBudgetService(session).status(company_id, now=NOW)

    assert status["paused"] is True
    assert status["paused_reason"] == "company_hourly"
    assert status["hour_remaining"] == 0
    assert status["day_remaining"] == (
        settings.similarity_budget_daily_calls
        - settings.similarity_budget_hourly_calls
    )


def test_the_next_hour_is_a_fresh_allowance_and_nothing_rolls_over():
    company_id = _company()
    settings = get_settings()
    _record(company_id, settings.similarity_budget_hourly_calls)

    with SessionLocal() as session:
        next_hour = AIBudgetService(session).status(
            company_id, now=NOW + timedelta(hours=1)
        )

    assert next_hour["paused"] is False
    assert next_hour["hour_used"] == 0
    # The day still remembers the call: an hour reset is not a day reset.
    assert next_hour["day_used"] == settings.similarity_budget_hourly_calls


def test_a_spent_daily_allowance_pauses_until_local_midnight():
    company_id = _company()
    settings = get_settings()
    # Spread the calls across hours of the same local day so the hourly
    # allowance is not the first limit reached: the day is what is spent.
    _record(company_id, 20, at=NOW - timedelta(hours=6))
    _record(company_id, 20, at=NOW - timedelta(hours=4))
    _record(
        company_id,
        settings.similarity_budget_daily_calls - 40,
        at=NOW,
    )

    with SessionLocal() as session:
        today = AIBudgetService(session).status(company_id, now=NOW)
        tomorrow = AIBudgetService(session).status(
            company_id, now=NOW + timedelta(days=1)
        )

    assert today["paused"] is True
    assert today["paused_reason"] == "company_daily"
    assert today["hour_used"] == settings.similarity_budget_daily_calls - 40
    assert tomorrow["paused"] is False
    assert tomorrow["day_used"] == 0


def test_the_global_guard_pauses_every_company():
    first = _company()
    second = _company()
    settings = get_settings()
    half = settings.similarity_budget_global_hourly_calls // 2
    _record(first, half)
    _record(second, settings.similarity_budget_global_hourly_calls - half)

    with SessionLocal() as session:
        status = AIBudgetService(session).status(first, now=NOW)

    # This company has spent much less than its own allowance; the shared key
    # is what ran out, and the reason says so.
    assert status["paused"] is True
    assert status["paused_reason"] == "global_hourly"
    assert status["hour_used"] == half


def test_the_drain_pauses_without_calling_the_provider():
    company_id, _tender_id = _prepared("no")
    settings = get_settings()
    # The drain reads the clock itself (it is a background pass, not a read
    # path), so this spend is recorded at the real "now": the fixed ``NOW``
    # above is there for the tests that pass it to ``status(now=...)``.
    _record(company_id, settings.similarity_budget_hourly_calls, at=utcnow())
    provider = RecordingProvider("no")

    metrics = SimilarityDrainService(ai=provider).drain(interval=0, max_batches=1)

    assert metrics["judged"] == 0
    assert metrics["paused"] == "company_hourly"
    assert provider.calls == 0
    assert metrics["paused_resets_at"]


def test_the_review_route_reports_the_budget(client, fake_email):
    headers = _api_company(client, fake_email)

    response = client.get("/api/discovery/review", headers=headers)

    assert response.status_code == 200, response.text
    budget = response.json()["budget"]
    settings = get_settings()
    assert budget["enabled"] is True
    assert budget["hour_limit"] == settings.similarity_budget_hourly_calls
    assert budget["day_limit"] == settings.similarity_budget_daily_calls
    assert budget["paused"] is False
    assert "digest" in response.json()
