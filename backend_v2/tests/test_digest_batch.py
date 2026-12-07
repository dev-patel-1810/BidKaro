"""The learned note is batched and its cache key is scoped to the notice.

Two boundaries are pinned here:

* a decision is counted and the note becomes due only after the batch
  threshold, at the next local midnight (staggered per company);
* a successful write clears the batch, and a decision about a different kind
  of work does not re-open a notice's stored answer.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.core.db import SessionLocal
from app.core.settings import get_settings
from app.core.time import utcnow
from app.models.work import Job
from app.repositories.identity import CompanyRepository
from app.repositories.intelligence import DigestScheduleRepository
from app.services.company_digest import DigestService, scoped_signature
from app.services.job_registry import register_handler
from app.services.scheduler import Scheduler
from app.services.similarity import SIMILARITY_VERSION


def _company() -> uuid.UUID:
    with SessionLocal() as session:
        company = CompanyRepository(session).create(
            name=f"Digest {uuid.uuid4().hex[:6]}",
            services=["road"],
            sectors=[],
            keywords=[],
            region="Maharashtra",
        )
        session.commit()
        return company.id


def _admin_handler(context):  # pragma: no cover - never executed here
    return None


def test_a_note_becomes_due_only_after_the_batch_threshold():
    settings = get_settings()
    company_id = _company()
    threshold = settings.digest_batch_threshold

    with SessionLocal() as session:
        service = DigestService(session)
        for _ in range(threshold - 1):
            service.note_decision(company_id)
        session.commit()
        before = service.schedule_out(company_id)

        service.note_decision(company_id)
        session.commit()
        after = service.schedule_out(company_id)

    assert before["pending"] == threshold - 1
    assert before["due"] is False
    assert after["pending"] == threshold
    assert after["due"] is True

    due = datetime.fromisoformat(after["due_at"])
    local = due.astimezone(ZoneInfo(settings.digest_schedule_timezone))
    offset = int(company_id) % (settings.digest_schedule_stagger_minutes + 1)
    assert local.hour * 60 + local.minute == offset
    # It is the next local midnight, not "some time soon".
    assert local.date() == (utcnow().astimezone(ZoneInfo(
        settings.digest_schedule_timezone
    )).date() + timedelta(days=1))


def test_a_successful_write_clears_the_batch():
    settings = get_settings()
    company_id = _company()
    with SessionLocal() as session:
        service = DigestService(session)
        for _ in range(settings.digest_batch_threshold):
            service.note_decision(company_id)
        session.commit()
        assert service.schedule_out(company_id)["due"] is True

        company = CompanyRepository(session).get(company_id)
        row = service.generate(company)
        schedule = service.schedule_out(company_id)

    assert row.version == 1
    assert schedule["pending"] == 0
    assert schedule["due"] is False
    assert schedule["due_at"] is None


def test_a_decision_about_other_work_does_not_change_this_notice_signature():
    road = SimpleNamespace(
        id=uuid.uuid4(),
        work_title="Road resurfacing of NH-48",
        work_type=None,
    )
    scanning = {
        "tender_id": str(uuid.uuid4()),
        "verdict": "not_relevant",
        "matched_terms": ["document scanning"],
        "work_types": [],
        "title": "Digitisation of court records",
    }
    # A notice that references no decided phrase has no note dependency.
    assert scoped_signature([scanning], road) == ""

    lift = {
        "tender_id": str(uuid.uuid4()),
        "verdict": "not_relevant",
        "matched_terms": ["lift maintenance"],
        "work_types": [],
        "title": "Maintenance of two lifts",
    }
    assert scoped_signature([scanning, lift], road) == ""

    road_decision = {
        "tender_id": str(uuid.uuid4()),
        "verdict": "relevant",
        "matched_terms": ["road resurfacing"],
        "work_types": [],
        "title": "Road resurfacing of a state highway",
    }
    with_road = scoped_signature([scanning, road_decision], road)
    assert with_road != ""

    changed_other = dict(scanning, verdict="relevant")
    assert scoped_signature([changed_other, road_decision], road) == with_road

    changed_road = dict(road_decision, verdict="not_relevant")
    assert scoped_signature([scanning, changed_road], road) != with_road


def test_a_stored_answer_stays_current_when_only_other_work_is_learned():
    from app.services.similarity import judgment_is_current

    road = SimpleNamespace(
        id=uuid.uuid4(),
        work_title="Road resurfacing of NH-48",
        work_type=None,
    )
    road_decision = {
        "tender_id": str(uuid.uuid4()),
        "verdict": "relevant",
        "matched_terms": ["road resurfacing"],
        "work_types": [],
        "title": "Road resurfacing",
    }
    scan_decision = {
        "tender_id": str(uuid.uuid4()),
        "verdict": "not_relevant",
        "matched_terms": ["document scanning"],
        "work_types": [],
        "title": "Digitisation",
    }
    signature = scoped_signature([road_decision], road)
    judgment = SimpleNamespace(
        prompt_version=SIMILARITY_VERSION, digest_signature=signature
    )

    assert judgment_is_current(
        judgment, scoped_signature([road_decision, scan_decision], road)
    )
    assert not judgment_is_current(
        judgment,
        scoped_signature(
            [dict(road_decision, verdict="not_relevant")], road
        ),
    )


def test_the_scheduler_queues_a_due_note_once():
    company_id = _company()
    with SessionLocal() as session:
        row = DigestScheduleRepository(session).get_or_create(company_id)
        row.pending = get_settings().digest_batch_threshold
        row.due_at = utcnow() - timedelta(minutes=1)
        session.commit()

    register_handler("generate_company_digest", _admin_handler)
    assert Scheduler()._enqueue_digests_if_due() is True
    # A second tick must not queue the same batch again.
    assert Scheduler()._enqueue_digests_if_due() is False

    with SessionLocal() as session:
        jobs = list(
            session.scalars(
                select(Job).where(Job.kind == "generate_company_digest")
            ).all()
        )
    assert len(jobs) == 1
    assert jobs[0].company_id == company_id
    assert jobs[0].payload["company_id"] == str(company_id)
