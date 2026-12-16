"""The nightly job: a listing pass, then the details it made worth reading.

What these tests pin down, because a nightly run is unattended:

* the job stores the feed's pages and reports counts, not just "done";
* the allowance running out, or the captcha being refused, is a **partial** with
  every stored page kept — a sweep that did not finish must not reset the
  nightly clock;
* a cancel is noticed at a page boundary and keeps what was already stored;
* the detail pass reads each tender **once**, is bounded, and prefers the
  tenders somebody saved over the rest of the open corpus;
* a detail the portal refuses stores nothing at all.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select, text

from app.core.db import SessionLocal
from app.core.settings import get_settings
from app.core.time import utcnow
from app.discovery import handlers, portal_mail
from app.discovery.handlers import handle_fetch_details, handle_sweep_portal
from app.models.assessment import CompanyTender
from app.models.corpus import Tender, TenderDetail
from app.models.identity import Company, User
from app.models.work import Job
from app.services.job_registry import clear_handlers, register_handler
from app.services.job_types import JobCancelled, JobParked
from tests.helpers import FakePortal, feed_row


class Context:
    """The slice of a job context these handlers use."""

    def __init__(
        self,
        *,
        payload=None,
        cancel_after: int | None = None,
        job_id: uuid.UUID | None = None,
    ) -> None:
        self.job_id = job_id or uuid.uuid4()
        # No run row: ``discovery_candidates.run_id`` is a foreign key, and a
        # test that invented one would be asserting against a row that cannot
        # exist.
        self.run_id = None
        self.payload = payload or {}
        self.cancel_after = cancel_after
        self.beats = 0
        #: What the pass reported while it ran, so a test can assert it was
        #: visible rather than only correct at the end.
        self.reports: list[dict] = []

    def heartbeat(self) -> None:
        self.beats += 1
        if self.cancel_after is not None and self.beats > self.cancel_after:
            raise JobCancelled("cancelled by the user")

    def progress(self, metrics: dict) -> None:
        self.reports.append(dict(metrics))


class ParkingContext(Context):
    """A context whose ``park`` records the challenge and unwinds, as the real one does."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.challenges: list[dict] = []

    def park(self, *, kind, context=None, image_path=None, expires_at=None) -> None:
        self.challenges.append(
            {"kind": kind, "context": context or {}, "image_path": image_path}
        )
        raise JobParked(uuid.uuid4())


def _use(monkeypatch, portal: FakePortal) -> FakePortal:
    monkeypatch.setattr(handlers, "_portal", lambda settings: portal.session())
    return portal


def _rows(count: int) -> list[dict]:
    return [
        feed_row(
            f"2026_NHAI_{index}_1",
            work_item_id=f"item-{index}",
            title=f"Road work {index}",
        )
        for index in range(count)
    ]


def _feed(count: int) -> FakePortal:
    """A portal whose detail answers for the tender each row names."""

    return FakePortal(
        _rows(count),
        tender_ids={f"item-{index}": f"2026_NHAI_{index}_1" for index in range(count)},
    )


def _count(model) -> int:
    with SessionLocal() as db:
        return int(db.scalar(select(func.count()).select_from(model)) or 0)


# -- the listing pass ------------------------------------------------------- #


def test_the_job_stores_the_feed_and_reports_what_it_read(monkeypatch):
    portal = _use(monkeypatch, _feed(3))

    result = handle_sweep_portal(Context())

    assert result.state == "done"
    assert result.metrics["stored"] == 3
    assert result.metrics["pages"] == 1
    assert result.metrics["rows_seen"] == 3
    assert result.metrics["total_available"] == 3
    assert result.metrics["stopped"] == "done"
    assert _count(Tender) == 3
    # One listing call for one page of three rows: the sweep spends its
    # allowance on rows, not on clicks.
    assert len(portal.listing_calls) == 1


def test_the_allowance_running_out_is_a_partial_that_keeps_its_pages(monkeypatch):
    portal = _use(monkeypatch, _feed(140))
    # Refuse the second page, as the portal does after a handful of calls.
    portal.listing.limit_offsets = {70}

    result = handle_sweep_portal(Context())

    assert result.state == "partial"
    assert result.metrics["stopped"] == "limited"
    assert result.metrics["pages"] == 1
    assert result.metrics["stored"] == 70
    assert result.metrics["next_offset"] == 70
    assert "allowance ran out" in (result.notes or "")
    assert _count(Tender) == 70


def test_the_job_reports_its_counters_while_it_is_still_reading(monkeypatch):
    """A pass has no window to watch, so the run itself carries the numbers."""

    portal = _use(monkeypatch, _feed(140))
    portal.listing.limit_offsets = {70}

    context = Context()
    result = handle_sweep_portal(context)

    assert result.state == "partial"
    # One report per stored page, counted up as it went, ending on the page the
    # portal refused: this is what ``JobOut.progress`` serves while the panel
    # polls, so a long pass never looks like a spinner with no numbers.
    assert [item["pages"] for item in context.reports] == [1]
    assert context.reports[0]["stored"] == 70
    assert context.reports[0]["stopped"] in {"running", "limited"}


def test_a_refused_captcha_is_a_partial_and_never_a_silent_done(monkeypatch):
    portal = _use(monkeypatch, _feed(140))
    portal.listing.rejected_offsets = {70}

    result = handle_sweep_portal(Context())

    assert result.state == "partial"
    # No answer was ever sent, so nothing was refused: with no reader and no
    # person the wall reads as the meter, which a manual sweep can clear. It is
    # never a silent ``done``.
    assert result.metrics["stopped"] == "limited"
    assert result.metrics["strikes"] == 0
    assert _count(Tender) == 70


def test_a_cancel_stops_at_the_next_page_and_keeps_what_was_stored(monkeypatch):
    _use(monkeypatch, _feed(210))

    with_id = Context(cancel_after=1)
    try:
        handle_sweep_portal(with_id)
    except JobCancelled:
        pass
    else:  # pragma: no cover - the heartbeat must raise
        raise AssertionError("a cancelled sweep kept going")

    # The page in flight was committed; the next one never started.
    assert _count(Tender) == 70
    assert with_id.beats >= 2


def test_a_finished_pass_queues_the_detail_pass(monkeypatch):
    _use(monkeypatch, _feed(2))
    clear_handlers()
    register_handler("fetch_tender_details", lambda context: None)

    handle_sweep_portal(Context())

    with SessionLocal() as db:
        kinds = set(db.scalars(select(Job.kind)).all())
    assert "fetch_tender_details" in kinds


def test_a_partial_pass_still_queues_the_detail_pass(monkeypatch):
    """A pass cut short still stored rows, and those rows deserve their detail.

    A person who stops a sweep after 300 tenders has 300 half-read records, and
    a pass the meter ended is no different. The detail pass is queued for *any*
    stop that stored or changed something, so this is ``partial``, not ``done``.
    """

    portal = _use(monkeypatch, _feed(140))
    portal.listing.limit_offsets = {70}
    clear_handlers()
    register_handler("fetch_tender_details", lambda context: None)

    result = handle_sweep_portal(Context())

    assert result.state != "done"
    with SessionLocal() as db:
        kinds = set(db.scalars(select(Job.kind)).all())
    assert "fetch_tender_details" in kinds


def test_a_pass_that_changed_nothing_queues_no_detail_pass(monkeypatch):
    """A re-read of a page the corpus already holds is not a reason to work.

    Every open tender already has its row and its published content, so a night
    where the portal says exactly what it said yesterday must not spend a detail
    pass, a classification pass or a snapshot on itself.
    """

    existing = _feed(2)
    _use(monkeypatch, existing)
    handle_sweep_portal(Context())

    with SessionLocal() as db:
        db.execute(text("DELETE FROM jobs"))
        db.execute(text("DELETE FROM runs"))
        db.commit()

    portal = _use(monkeypatch, _feed(2))
    clear_handlers()
    register_handler("fetch_tender_details", lambda context: None)

    result = handle_sweep_portal(Context())

    assert result.metrics["stored"] == 0
    assert result.metrics["updated"] == 0
    assert result.metrics["seen"] == 2
    with SessionLocal() as db:
        kinds = set(db.scalars(select(Job.kind)).all())
    assert "fetch_tender_details" not in kinds


def test_a_changed_pass_queues_the_detail_pass_and_a_second_does_not_stack_one(monkeypatch):
    """One depth pass at a time: two changed sweeps are still one queue entry.

    A sweep that stored a row queues the pass, and so does the next night's if a
    field moved. Without the guard those would stack, and two passes would ask
    the portal about the same tenders at once.
    """

    _use(monkeypatch, _feed(1))
    handle_sweep_portal(Context())

    # The next night's row states a different value, so this pass is a change.
    changed = FakePortal(
        [feed_row("2026_NHAI_0_1", work_item_id="item-0", title="Road work 0", value="9,99,999.00")],
        tender_ids={"item-0": "2026_NHAI_0_1"},
    )
    _use(monkeypatch, changed)
    clear_handlers()
    register_handler("fetch_tender_details", lambda context: None)

    result = handle_sweep_portal(Context())

    assert result.metrics["updated"] == 1
    with SessionLocal() as db:
        queued = list(
            db.scalars(
                select(Job).where(Job.kind == "fetch_tender_details")
            ).all()
        )
    assert len(queued) == 1


# -- the meter, answered by a person --------------------------------------- #


def test_a_manual_sweep_parks_with_the_picture_and_keeps_its_session(monkeypatch):
    portal = _use(monkeypatch, _feed(140))
    portal.listing.limit_offsets = {70}
    context = ParkingContext(payload={"trigger": "manual"})

    with pytest.raises(JobParked):
        handle_sweep_portal(context)

    assert _count(Tender) == 70
    challenge = context.challenges[0]
    # The route routes the answer by this, and the picture is the portal's own.
    assert challenge["context"]["transport"] == "feed"
    assert challenge["context"]["offset"] == 70
    assert challenge["image_path"]
    # The session that drew the picture is still alive: the answer belongs to it.
    assert portal_mail.session_for(context.job_id) is not None


def test_the_answer_resumes_the_sweep_from_the_page_it_stopped_at(monkeypatch):
    portal = _use(monkeypatch, _feed(140))
    portal.listing.limit_offsets = {70}
    first = ParkingContext(payload={"trigger": "manual"})
    with pytest.raises(JobParked):
        handle_sweep_portal(first)

    # The person answers; the route delivers it before the job is queued again.
    assert portal_mail.deliver(first.job_id, "S1N23S") is True

    second = ParkingContext(payload={"trigger": "manual"}, job_id=first.job_id)
    result = handle_sweep_portal(second)

    assert result.state == "done"
    # The attempt picked up at the page it was refused on: it stored the rows it
    # had not seen yet and did not re-read the page already committed.
    assert result.metrics["resumed_from"] == 70
    assert result.metrics["stored"] == 70
    assert _count(Tender) == 140
    # The answer travelled in the listing payload exactly once, on the offset
    # that was refused.
    answered = [call for call in portal.listing_calls if call.get("captcha")]
    assert [(call["offset"], call["captcha"]) for call in answered] == [
        (70, "S1N23S")
    ]
    # The session is closed once the pass is finished, and the answer is gone.
    assert portal_mail.session_for(first.job_id) is None
    assert portal_mail.has_answer(first.job_id) is False


def test_a_refused_answer_is_a_strike_and_parks_again_with_a_new_picture(monkeypatch):
    portal = _use(monkeypatch, _feed(140))
    portal.listing.limit_offsets = {70}
    portal.listing.rejected_offsets = {70}
    first = ParkingContext(payload={"trigger": "manual"})
    with pytest.raises(JobParked):
        handle_sweep_portal(first)

    portal_mail.deliver(first.job_id, "WRONG1")
    second = ParkingContext(payload={"trigger": "manual"}, job_id=first.job_id)

    with pytest.raises(JobParked):
        handle_sweep_portal(second)

    # A wrong answer destroys the picture, so the person is shown a new one and
    # the same page is still refused: no page was skipped and none invented.
    assert len(second.challenges) == 1
    assert _count(Tender) == 70
    assert portal_mail.has_answer(first.job_id) is False


def test_a_scheduled_sweep_reports_the_meter_instead_of_parking(monkeypatch):
    portal = _use(monkeypatch, _feed(140))
    portal.listing.limit_offsets = {70}
    context = ParkingContext(payload={"trigger": "scheduled"})

    result = handle_sweep_portal(context)

    # Nobody is at the machine at midnight: a parked challenge would hold the
    # job until it expired and then retry a sweep no one is watching.
    assert context.challenges == []
    assert result.state == "partial"
    assert result.metrics["stopped"] == "limited"
    assert portal_mail.session_for(context.job_id) is None


def test_the_answer_is_dropped_when_the_job_is_closed(monkeypatch):
    portal = _use(monkeypatch, _feed(140))
    portal.listing.limit_offsets = {70}
    context = ParkingContext(payload={"trigger": "manual"})
    with pytest.raises(JobParked):
        handle_sweep_portal(context)
    portal_mail.deliver(context.job_id, "S1N23S")

    handlers.close_job_session("sweep_portal", context.job_id)

    # A cancelled sweep must not keep a live cookie or a typed answer.
    assert portal_mail.session_for(context.job_id) is None
    assert portal_mail.has_answer(context.job_id) is False


# -- the detail pass -------------------------------------------------------- #


def _seed_listing(monkeypatch, count: int = 2) -> FakePortal:
    portal = _use(monkeypatch, _feed(count))
    handle_sweep_portal(Context())
    return portal


def test_the_detail_pass_reads_each_open_tender_once(monkeypatch):
    portal = _seed_listing(monkeypatch)
    portal.details.calls.clear()

    result = handle_fetch_details(Context())

    assert result.state == "done"
    assert result.metrics["stored"] == 2
    assert result.metrics["failed"] == 0
    assert result.metrics["files"] == 8
    assert _count(TenderDetail) == 2
    # Two tenders, one detail call each: no tender is asked about twice.
    assert len(portal.detail_calls) == 2

    portal.details.calls.clear()
    again = handle_fetch_details(Context())

    assert again.metrics["pending"] == 0
    assert portal.detail_calls == []
    assert _count(TenderDetail) == 2


def test_the_detail_pass_is_bounded(monkeypatch):
    _seed_listing(monkeypatch, count=3)

    result = handle_fetch_details(Context(payload={"limit": 2}))

    assert result.metrics["pending"] == 2
    assert result.metrics["stored"] == 2
    assert _count(TenderDetail) == 2


def test_a_tender_somebody_saved_is_read_before_the_rest(monkeypatch):
    portal = _seed_listing(monkeypatch, count=3)
    with SessionLocal() as db:
        # The *oldest* row is the one a company saved, so arrival order would
        # read it last.
        oldest = db.scalar(select(Tender.id).order_by(Tender.created_at.asc()))
        company = Company(name="Acme Infra")
        db.add(company)
        # The id exists only after a flush, and the user's row needs it.
        db.flush()
        db.add(
            User(
                company_id=company.id,
                email=f"save-{uuid.uuid4().hex[:6]}@example.com",
                full_name="Asha Rao",
            )
        )
        db.add(
            CompanyTender(
                company_id=company.id, tender_id=oldest, saved_at=utcnow()
            )
        )
        db.commit()

    result = handle_fetch_details(Context(payload={"limit": 1}))

    assert result.metrics["stored"] == 1
    with SessionLocal() as db:
        read = db.scalar(select(TenderDetail.tender_id))
    assert read == oldest


def test_a_refused_detail_is_reported_and_stores_nothing(monkeypatch):
    _seed_listing(monkeypatch, count=1)
    portal = FakePortal([], refuse_detail=True)
    _use(monkeypatch, portal)

    result = handle_fetch_details(Context())

    assert result.state == "partial"
    assert result.metrics["failed"] == 1
    assert result.metrics["stored"] == 0
    assert result.metrics["failures"] == {"limited": 1}
    assert _count(TenderDetail) == 0


def test_the_detail_pass_says_so_when_there_is_nothing_to_read(monkeypatch):
    portal = _use(monkeypatch, FakePortal([]))
    handle_sweep_portal(Context())
    portal.details.calls.clear()

    result = handle_fetch_details(Context())

    assert result.metrics["pending"] == 0
    assert portal.detail_calls == []
    assert "already has its detail" in (result.notes or "")


def test_a_closed_tender_is_not_read_because_it_can_no_longer_change_a_decision(
    monkeypatch,
):
    from datetime import datetime, timezone

    _seed_listing(monkeypatch, count=1)
    with SessionLocal() as db:
        tender = db.scalar(select(Tender))
        tender.closing_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
        db.commit()

    result = handle_fetch_details(Context())

    assert result.metrics["pending"] == 0
    assert _count(TenderDetail) == 0


def test_the_settings_carry_the_two_caps_these_passes_read():
    settings = get_settings()

    assert settings.portal_detail_batch >= 0
    assert settings.sweep_max_pages >= 0


# -- the answer route ------------------------------------------------------- #


def test_the_app_carries_a_listing_answer_into_the_sweeps_mailbox(client, fake_email):
    from datetime import timedelta

    from sqlalchemy import text

    from app.core.time import utcnow
    from app.repositories.work import JobRepository
    from app.services.jobs import JobService
    from tests.helpers import auth_header, verify

    owner = verify(client, fake_email, email="sweep-answer@example.com")
    headers = auth_header(owner["access_token"])

    with SessionLocal() as db:
        job, _ = JobService(db).enqueue(
            kind="sweep_portal", company_id=None, payload={"trigger": "manual"}
        )
        job_id = job.id
        jobs = JobRepository(db)
        job = jobs.get(job_id, for_update=True)
        job.state = "running"
        db.flush()
        jobs.park(
            job.id,
            challenge_kind="captcha",
            # This is the marker the route reads: the answer goes to the sweep's
            # mailbox, not into a browser page.
            context={"transport": "feed", "offset": 70},
            image_path=None,
            expires_at=utcnow() + timedelta(minutes=10),
        )
        db.commit()

    portal_mail.hold(job_id, _feed(0).session())
    try:
        answered = client.post(
            f"/api/jobs/{job_id}/challenge/answer",
            headers=headers,
            json={"answer": "S1N23S"},
        )
        assert answered.status_code == 200, answered.text
        assert answered.json()["accepted"] is True
        # The job is queued again only once its answer is waiting.
        assert answered.json()["job"]["state"] == "queued"
        assert portal_mail.take_answer(job_id) == "S1N23S"
        assert "S1N23S" not in answered.text

        # The answer is nowhere on disk: not in a challenge, a job error or a
        # run metric.
        with SessionLocal() as db:
            dump = " ".join(
                str(row)
                for row in db.execute(
                    text(
                        "select context::text from challenges "
                        "union all select last_error from jobs "
                        "union all select metrics::text from runs"
                    )
                ).scalars()
                if row is not None
            )
        assert "S1N23S" not in dump
    finally:
        portal_mail.release(job_id)


def test_answering_a_sweep_whose_session_is_gone_is_refused_not_queued(
    client, fake_email
):
    from datetime import timedelta

    from app.core.time import utcnow
    from app.repositories.work import JobRepository
    from app.services.jobs import JobService
    from tests.helpers import auth_header, verify

    owner = verify(client, fake_email, email="sweep-gone@example.com")
    headers = auth_header(owner["access_token"])

    with SessionLocal() as db:
        job, _ = JobService(db).enqueue(
            kind="sweep_portal", company_id=None, payload={"trigger": "manual"}
        )
        job_id = job.id
        jobs = JobRepository(db)
        job = jobs.get(job_id, for_update=True)
        job.state = "running"
        db.flush()
        jobs.park(
            job.id,
            challenge_kind="captcha",
            context={"transport": "feed", "offset": 70},
            image_path=None,
            expires_at=utcnow() + timedelta(minutes=10),
        )
        db.commit()

    # The process restarted, so the cookie that drew the picture is gone. An
    # answer with no session to carry it into must not leave the job queued
    # waiting for a sweep that is not there.
    answered = client.post(
        f"/api/jobs/{job_id}/challenge/answer",
        headers=headers,
        json={"answer": "S1N23S"},
    )

    assert answered.status_code == 409
    with SessionLocal() as db:
        assert db.get(Job, job_id).state == "needs_you"
