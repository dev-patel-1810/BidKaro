"""The feed sweep: what it stores, what it counts, and where it resumes.

These are the guarantees the nightly run rests on:

* a page is committed before the next one is asked for;
* a tender is stored once and seen on every pass, so a sighting is recorded
  without rewriting the tender;
* a refusal keeps every page already stored and leaves a resume point;
* an old resume point is not trusted, because the feed moves under it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from app.core.db import SessionLocal
from app.core.settings import get_settings
from app.discovery.sweep import CHECKPOINT_KEY, FeedSweeper
from app.models.corpus import Tender
from app.models.intelligence import TenderObservation
from app.models.workflow import TenderSnapshot
from app.repositories.work import AppStateRepository
from tests.helpers import FakeListingPortal, feed_row


def _count(model) -> int:
    with SessionLocal() as session:
        return int(session.scalar(select(func.count()).select_from(model)) or 0)


def _portal(rows: list[dict]) -> FakeListingPortal:
    return FakeListingPortal(rows)


def _sweeper(
    page_size: int | None = None, strikes: int | None = None, **kwargs
) -> FeedSweeper:
    settings = get_settings()
    updates: dict = {}
    if page_size is not None:
        updates["portal_page_size"] = page_size
    if strikes is not None:
        # The strike limit is a deployment knob (``CAPTCHA_MAX_STRIKES``). A test
        # about what happens *at* the limit states its own number rather than
        # inheriting a machine's ``.env``.
        updates["captcha_max_strikes"] = strikes
    if updates:
        settings = settings.model_copy(update=updates)
    return FeedSweeper(settings, **kwargs)


def test_a_pass_stores_every_row_and_clears_its_checkpoint():
    portal = _portal(
        [feed_row(f"2026_NHAI_{index}_1", title=f"Road work {index}") for index in range(5)]
    )
    with portal.session() as session:
        result = _sweeper().sweep(portal=session)

    assert result.stopped == "done"
    assert result.stored == 5
    assert result.updated == 0
    assert result.rejected == 0
    assert result.next_offset is None
    assert result.total == 5
    assert _count(Tender) == 5
    assert _count(TenderObservation) == 5

    with SessionLocal() as check:
        assert AppStateRepository(check).get(CHECKPOINT_KEY) is None


def test_a_second_pass_sees_but_does_not_update_or_snapshot():
    """A re-read that says the same thing is a sighting, not a change.

    The rows are the portal's own and they have not moved, so the only honest
    count is ``seen``: storing them again as "updated" would make any tender
    look freshly changed every night and would spend a snapshot on nothing.
    """

    rows = [feed_row(f"2026_NHAI_{index}_1", title=f"Road work {index}") for index in range(3)]
    portal = _portal(rows)
    with portal.session() as first:
        assert _sweeper().sweep(portal=first).stored == 3
    snapshots = _count(TenderSnapshot)
    with SessionLocal() as before:
        updated_at = {
            tender.id: tender.updated_at for tender in before.scalars(select(Tender)).all()
        }

    with portal.session() as second:
        result = _sweeper().sweep(portal=second)

    assert result.stored == 0
    assert result.updated == 0
    assert result.seen == 3
    # Same rows, same values: no snapshot row, and a fresh sighting for each.
    assert _count(TenderSnapshot) == snapshots
    assert _count(Tender) == 3
    assert _count(TenderObservation) == 6
    # The write left the rows alone, including when they were last touched: an
    # unchanged read is not a modification of the record.
    with SessionLocal() as after:
        for tender in after.scalars(select(Tender)).all():
            assert tender.updated_at == updated_at[tender.id]


def test_a_changed_value_is_recorded_as_a_change_not_a_blind_overwrite():
    first = [feed_row("2026_NHAI_1_1", title="Road work", value="1,00,000.00")]
    with _portal(first).session() as session:
        _sweeper().sweep(portal=session)

    changed = [feed_row("2026_NHAI_1_1", title="Road work", value="2,00,000.00")]
    with _portal(changed).session() as session:
        result = _sweeper().sweep(portal=session)

    assert result.updated == 1
    with SessionLocal() as check:
        tender = check.scalar(select(Tender))
        assert str(tender.value_amount) == "200000.00"
    assert _count(TenderSnapshot) == 2


def test_the_limit_keeps_what_was_stored_and_leaves_a_resume_point():
    rows = [feed_row(f"2026_NHAI_{index}_1") for index in range(6)]
    portal = _portal(rows)
    portal.limit_offsets = {2}

    with portal.session() as session:
        result = _sweeper(page_size=2).sweep(portal=session)

    assert result.stopped == "limited"
    assert result.stored == 2
    assert result.next_offset == 2
    assert _count(Tender) == 2
    assert result.notes and "allowance" in result.notes[0]

    with SessionLocal() as check:
        stored = AppStateRepository(check).get(CHECKPOINT_KEY)
    assert stored["offset"] == 2


def test_a_resumed_pass_continues_at_the_checkpoint_and_finishes():
    rows = [feed_row(f"2026_NHAI_{index}_1") for index in range(6)]
    portal = _portal(rows)
    portal.limit_offsets = {2}
    with portal.session() as session:
        assert _sweeper(page_size=2).sweep(portal=session).stopped == "limited"

    # The allowance is available again: the refused offset now answers.
    portal.limit_offsets = set()
    portal.calls.clear()
    with portal.session() as session:
        result = _sweeper(page_size=2).sweep(portal=session)

    assert result.resumed_from == 2
    assert portal.listing_calls[0]["offset"] == 2
    assert result.stopped == "done"
    assert _count(Tender) == 6


def test_a_stale_checkpoint_is_ignored_because_the_feed_moved_under_it():
    rows = [feed_row(f"2026_NHAI_{index}_1") for index in range(4)]
    stale = datetime.now(timezone.utc) - timedelta(days=2)
    with SessionLocal() as session:
        AppStateRepository(session).set(
            CHECKPOINT_KEY, {"offset": 140, "at": stale.isoformat(), "run_id": None}
        )
        session.commit()

    portal = _portal(rows)
    with portal.session() as session:
        result = _sweeper().sweep(portal=session)

    assert result.resumed_from is None
    assert portal.listing_calls[0]["offset"] == 0
    assert result.stored == 4
    assert any("too old" in note for note in result.notes)


def test_a_row_with_a_passed_deadline_is_reported_not_stored():
    rows = [
        feed_row("2026_NHAI_1_1", title="Live road work"),
        feed_row("2026_NHAI_2_1", title="Expired road work", closing="01-Jan-2020 06:00 PM"),
    ]
    with _portal(rows).session() as session:
        result = _sweeper().sweep(portal=session)

    assert result.stored == 1
    assert result.rejected == 1
    assert result.rejections == ["The closing date is in the past."]
    assert _count(Tender) == 1


def test_a_cancelled_pass_stops_at_a_page_boundary():
    rows = [feed_row(f"2026_NHAI_{index}_1") for index in range(6)]

    def stop() -> bool:
        return _count(Tender) >= 2

    with _portal(rows).session() as session:
        result = _sweeper(page_size=2).sweep(portal=session, should_stop=stop)

    assert result.stopped == "cancelled"
    assert result.next_offset == 2
    assert _count(Tender) == 2
    assert result.pages == 1


class Handler:
    """An answerer that always answers, and counts what the portal said."""

    def __init__(self, answer: str = "Bek7uf") -> None:
        self.answer_text = answer
        self.drawn = 0
        self.sent = 0
        self.strikes = 0
        self.last_note: str | None = None

    def answer(self, offset: int) -> str:
        self.drawn += 1
        self.sent += 1
        return self.answer_text

    def accepted(self) -> None:
        self.last_note = "accepted"

    def rejected(self) -> None:
        self.strikes += 1
        self.last_note = "refused"


def test_a_pass_reports_its_numbers_after_every_page():
    """A sweep has no window to watch, so its own counters are the report."""

    rows = [feed_row(f"2026_NHAI_{index}_1") for index in range(6)]
    portal = _portal(rows)
    seen: list[dict] = []

    with portal.session() as session:
        result = _sweeper(page_size=2).sweep(portal=session, on_progress=seen.append)

    assert result.pages == 3
    # One report per stored page, counting up as it goes: a page that is
    # polling sees the pass move instead of a spinner with no numbers.
    assert [item["pages"] for item in seen] == [1, 2, 3]
    assert [item["stored"] for item in seen] == [2, 4, 6]
    # A page still being read is not a finished pass, and the report says so;
    # the terminal numbers are the run's own record.
    assert {item["stopped"] for item in seen} == {"running"}
    assert result.stopped == "done"


def test_a_scheduled_pass_with_a_spent_reader_reports_strikes_not_the_meter():
    """No person is present and the reader is out: that is a refusal, not the meter."""

    class SpentReader:
        strikes = 2

        @property
        def exhausted(self) -> bool:
            return True

        def answer(self, offset):
            return None

        def accepted(self) -> None:
            pass

        def rejected(self) -> None:
            pass

    rows = [feed_row(f"2026_NHAI_{index}_1") for index in range(4)]
    portal = _portal(rows)
    portal.limit_offsets = {0}

    with portal.session() as session:
        result = _sweeper(page_size=2).sweep(portal=session, handler=SpentReader())

    assert result.stopped == "strikes"
    assert result.stored == 0
    assert any("refused" in note for note in result.notes)


def test_an_answered_limit_continues_the_same_pass():
    rows = [feed_row(f"2026_NHAI_{index}_1") for index in range(6)]
    portal = _portal(rows)
    portal.limit_offsets = {2}
    handler = Handler()

    with portal.session() as session:
        result = _sweeper(page_size=2).sweep(portal=session, handler=handler)

    assert result.stopped == "done"
    assert result.stored == 6
    assert handler.sent == 1
    assert result.captcha_answers == 1
    assert result.captchas_drawn == 1
    assert result.strikes == 0
    # The answer was attached to the refused offset and to no other call.
    answered = [call for call in portal.listing_calls if "captcha" in call]
    assert [call["offset"] for call in answered] == [2]


def test_three_refused_answers_stop_the_run_and_keep_what_was_stored():
    rows = [feed_row(f"2026_NHAI_{index}_1") for index in range(6)]
    portal = _portal(rows)
    portal.limit_offsets = {2}
    portal.rejected_offsets = {2}
    handler = Handler("wrong!")

    with portal.session() as session:
        result = _sweeper(page_size=2, strikes=3).sweep(portal=session, handler=handler)

    assert result.stopped == "strikes"
    assert result.strikes == 3
    assert handler.strikes == 3
    # The two rows of the first page are stored and still there.
    assert _count(Tender) == 2
    assert result.next_offset == 2
    assert any("refused 3 captcha answers" in note for note in result.notes)


def test_a_fresh_session_is_answered_before_the_first_page_is_read():
    """The portal refuses the first call until a picture has been drawn."""

    rows = [feed_row(f"2026_NHAI_{index}_1") for index in range(4)]
    portal = _portal(rows)
    portal.needs_answer_first = True
    handler = Handler()

    with portal.session() as session:
        result = _sweeper(page_size=2).sweep(portal=session, handler=handler)

    assert result.stopped == "done"
    assert result.stored == 4
    assert handler.sent == 1
    assert result.strikes == 0
    assert any("captcha" in call for call in portal.listing_calls)


def test_a_pass_with_nobody_to_answer_stops_as_a_challenge_not_a_failure():
    """No reader, no person: the wall is reported and the pages are kept."""

    rows = [feed_row(f"2026_NHAI_{index}_1") for index in range(4)]
    portal = _portal(rows)
    portal.needs_answer_first = True

    with portal.session() as session:
        result = _sweeper(page_size=2).sweep(portal=session, handler=None)

    assert result.stopped == "challenge"
    assert result.pages == 0
    assert result.stored == 0
    assert result.next_offset == 0
    assert any("required a captcha answer" in note for note in result.notes)
