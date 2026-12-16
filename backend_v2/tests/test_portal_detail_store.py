"""Storing one tender detail: once, without emptying what the row already said.

The rules under test are the ones the nightly run rests on:

* a detail is read **once** — the second call asks the database, not the portal;
* what the detail states replaces the row's weaker value, and what it leaves
  blank leaves the row's value alone;
* the row's date is a day anchored at noon, and it never overwrites the time of
  day the detail stated;
* the files are stored as *references* with the code a download needs, not as
  documents we hold;
* a detail for a different tender, or one the portal refused, writes nothing.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import func, select

from app.core.db import SessionLocal
from app.core.settings import get_settings
from app.discovery.detail import IST
from app.discovery.detail_fetch import DetailFetcher
from app.discovery.sweep import FeedSweeper
from app.models.corpus import (
    Tender,
    TenderCover,
    TenderDetail,
    TenderDocumentRef,
    TenderLocator,
)
from app.models.workflow import Change, TenderSnapshot
from tests.helpers import (
    DETAIL_PATH,
    FakeDetailPortal,
    FakeListingPortal,
    detail_payload,
    feed_row,
)

WORK_ITEM = "jq2dnBMqPtfqDiSOSfaOQw"
TENDER_ID = "2026_BSNL_300427_1"


def _seed(*, closing: str = "31-Dec-2026 06:00 PM", work_item_id: str | None = WORK_ITEM) -> uuid.UUID:
    """Put one listing row in the corpus, as the nightly sweep does."""

    row = feed_row(
        TENDER_ID,
        work_item_id=work_item_id,
        title="Annual repair of trolley mounted generator sets",
        closing=closing,
        value="1,23,45,678.00",
    )
    if work_item_id is None:
        # A row with no opaque handle at all: the portal printed no id.
        row.pop("id", None)
    portal = FakeListingPortal([row])
    with portal.session() as session:
        FeedSweeper(get_settings()).sweep(portal=session)
    with SessionLocal() as db:
        return uuid.UUID(str(db.scalar(select(Tender.id))))


def _fetch(portal: FakeDetailPortal | None = None, tender_id: uuid.UUID | None = None):
    fetcher = DetailFetcher(get_settings())
    if portal is None:
        return fetcher.fetch(tender_id)
    with portal.session() as session:
        return fetcher.fetch(tender_id, portal=session)


def _count(model) -> int:
    with SessionLocal() as db:
        return int(db.scalar(select(func.count()).select_from(model)) or 0)


def _tender(tender_id: uuid.UUID) -> Tender:
    with SessionLocal() as db:
        return db.get(Tender, tender_id)


# -- the first read --------------------------------------------------------- #


def test_a_listing_row_keeps_the_work_item_id_the_detail_call_needs():
    tender_id = _seed()

    with SessionLocal() as db:
        locator = db.scalar(
            select(TenderLocator).where(TenderLocator.tender_id == tender_id)
        )

    assert locator is not None
    assert locator.portal_work_item_id == WORK_ITEM


def test_the_detail_is_stored_and_its_fields_replace_the_rows():
    tender_id = _seed()

    result = _fetch(FakeDetailPortal(), tender_id)

    assert result.status == "stored"
    assert result.changed is True
    assert result.files == 4
    assert result.covers == 2

    tender = _tender(tender_id)
    # The row said 1,23,45,678 and the detail says 8,26,107: the detail wins.
    assert tender.value_amount == Decimal("826107")
    assert tender.location == "RK nagar Chennai"
    assert tender.work_type == "Electrical Works"
    assert tender.extracted_from == "tender_detail"
    assert tender.closing_at is not None
    assert tender.closing_at.astimezone(IST).hour == 15


def test_the_whole_response_is_kept_so_a_fixed_mapping_can_be_reapplied():
    tender_id = _seed()

    _fetch(FakeDetailPortal(), tender_id)

    with SessionLocal() as db:
        row = db.scalar(select(TenderDetail).where(TenderDetail.tender_id == tender_id))

    assert row is not None
    assert row.work_item_id == WORK_ITEM
    assert row.content["work"]["product_category"] == "Electrical Works"
    assert row.raw_content["tenderDetails"]["tenderId"] == TENDER_ID
    assert row.content_sha256
    # The recorded body defers qualification to the documents, so the portal
    # stated none — which is recorded as such rather than as an empty block.
    assert row.qualification_stated is False
    assert row.qualification["refers_to_documents"] is True


def test_the_files_are_references_not_documents_we_hold():
    tender_id = _seed()

    _fetch(FakeDetailPortal(), tender_id)

    with SessionLocal() as db:
        refs = list(
            db.scalars(
                select(TenderDocumentRef).where(TenderDocumentRef.tender_id == tender_id)
            ).all()
        )

    assert len(refs) == 4
    nit = next(ref for ref in refs if ref.filename == "Tendernotice_1.pdf")
    assert nit.doc_code == "e1UzfmsxHdjyHiQYdnORdA"
    assert nit.doc_type == ".pdf"
    assert nit.source == "nit"
    # A cover document has a code and no name, and stays unnamed.
    unnamed = [ref for ref in refs if ref.filename is None]
    assert len(unnamed) == 2
    assert all(ref.doc_code for ref in unnamed)


def test_the_portals_covers_become_the_expected_document_list():
    tender_id = _seed()

    _fetch(FakeDetailPortal(), tender_id)

    with SessionLocal() as db:
        covers = list(
            db.scalars(
                select(TenderCover)
                .where(TenderCover.tender_id == tender_id)
                .order_by(TenderCover.cover_no.asc())
            ).all()
        )

    assert [cover.cover_no for cover in covers] == [1, 2]
    assert covers[0].doc_type == ".pdf"
    assert covers[1].doc_type == ".xls"


def test_the_change_the_detail_added_is_a_recorded_change():
    tender_id = _seed()

    _fetch(FakeDetailPortal(), tender_id)

    with SessionLocal() as db:
        keys = set(db.scalars(select(Change.field_key)).all())

    # The row said a date at noon; the detail said 3:00 PM, and that is a
    # difference a person deciding whether to bid needs to see.
    assert "closing_at" in keys


# -- once, and only once ---------------------------------------------------- #


def test_a_second_fetch_asks_the_database_and_not_the_portal():
    tender_id = _seed()
    first = FakeDetailPortal()
    assert _fetch(first, tender_id).status == "stored"

    second = FakeDetailPortal()
    result = _fetch(second, tender_id)

    assert result.status == "already"
    assert result.changed is False
    assert second.detail_calls == []
    assert _count(TenderDetail) == 1


def test_a_later_sweep_does_not_take_the_stated_time_back_to_noon():
    """The listing row states a day; the detail stated the time. Keep the time."""

    tender_id = _seed(closing="17-Dec-2026 11:59 PM")
    _fetch(FakeDetailPortal(), tender_id)
    stated = _tender(tender_id).closing_at
    assert stated is not None
    assert stated.astimezone(IST).hour == 15

    # The same row read again the next night, exactly as the sweep sees it.
    portal = FakeListingPortal(
        [
            feed_row(
                TENDER_ID,
                work_item_id=WORK_ITEM,
                closing="17-Dec-2026 11:59 PM",
            )
        ]
    )
    with portal.session() as session:
        FeedSweeper(get_settings()).sweep(portal=session)

    again = _tender(tender_id)
    assert again is not None
    assert again.closing_at == stated
    # And the fuller provenance is not downgraded by the weaker read.
    assert again.extracted_from == "tender_detail"


def test_a_different_day_from_the_listing_is_still_the_listing_s():
    """The rule protects a time, not a field: a moved deadline still moves."""

    tender_id = _seed(closing="17-Dec-2026 11:59 PM")
    _fetch(FakeDetailPortal(), tender_id)

    portal = FakeListingPortal(
        [
            feed_row(
                TENDER_ID,
                work_item_id=WORK_ITEM,
                closing="20-Dec-2026 05:00 PM",
            )
        ]
    )
    with portal.session() as session:
        FeedSweeper(get_settings()).sweep(portal=session)

    moved = _tender(tender_id)
    assert moved is not None
    assert moved.closing_at is not None
    assert moved.closing_at.astimezone(IST).date().day == 20


# -- what is not stored ----------------------------------------------------- #


def test_a_tender_with_no_work_item_id_is_reported_rather_than_guessed():
    tender_id = _seed(work_item_id=None)

    result = _fetch(FakeDetailPortal(), tender_id)

    assert result.status == "no_handle"
    assert "work item id" in (result.note or "")
    assert _count(TenderDetail) == 0


def test_a_detail_that_answers_for_another_tender_is_not_filed():
    tender_id = _seed()
    payload = detail_payload()
    payload["tenderDetails"]["tenderId"] = "2026_OTHER_999_1"

    result = _fetch(FakeDetailPortal(detail=payload), tender_id)

    assert result.status == "mismatch"
    assert "2026_OTHER_999_1" in (result.note or "")
    assert _count(TenderDetail) == 0
    assert _tender(tender_id).extracted_from == "listing_table"


def test_a_refused_detail_writes_nothing_at_all():
    tender_id = _seed()

    result = _fetch(FakeDetailPortal(refuse_detail=True), tender_id)

    assert result.status == "limited"
    assert _count(TenderDetail) == 0
    assert _count(TenderDocumentRef) == 0
    assert _tender(tender_id).value_amount == Decimal("12345678.00")


def test_a_tender_that_is_gone_is_reported_not_created():
    result = _fetch(FakeDetailPortal(), uuid.uuid4())

    assert result.status == "missing"
    assert _count(TenderDetail) == 0


# -- what still needs a read ------------------------------------------------ #


def test_pending_lists_the_tenders_without_a_detail_and_drops_them_after():
    first = _seed()
    fetcher = DetailFetcher(get_settings())

    before = fetcher.pending(limit=10)
    assert first in before

    _fetch(FakeDetailPortal(), first)

    assert first not in fetcher.pending(limit=10)


def test_pending_ignores_a_tender_whose_deadline_has_passed():
    from datetime import datetime, time, timezone

    tender_id = _seed()
    # A closed tender's detail can no longer change a decision.
    with SessionLocal() as db:
        tender = db.get(Tender, tender_id)
        tender.closing_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
        db.commit()

    assert tender_id not in DetailFetcher(get_settings()).pending(limit=10)


def test_the_snapshot_stays_one_row_per_change_not_one_per_read():
    tender_id = _seed()
    _fetch(FakeDetailPortal(), tender_id)
    snapshots = _count(TenderSnapshot)

    # The second read returns "already" and touches nothing.
    _fetch(FakeDetailPortal(), tender_id)

    assert _count(TenderSnapshot) == snapshots


def test_asking_for_one_tender_reads_that_one_and_nothing_else():
    """The person-initiated path is aimed, not widened.

    A sweep's pass takes the oldest open work by priority; this one takes the
    named tender and stops, even though other tenders are equally pending.
    """

    first = _seed()
    portal = FakeListingPortal(
        [feed_row("2026_NHAI_900001_1", work_item_id="second-handle", title="Road work")]
    )
    with portal.session() as session:
        FeedSweeper(get_settings()).sweep(portal=session)

    fetcher = DetailFetcher(get_settings())
    assert len(fetcher.pending(limit=10)) == 2

    assert fetcher.asked([str(first)]) == [first]


def test_asking_again_for_a_tender_that_has_its_detail_costs_nothing():
    tender_id = _seed()
    _fetch(FakeDetailPortal(), tender_id)

    # Already read is not an error and not a second request: the panel asked,
    # the answer is "you have it".
    assert DetailFetcher(get_settings()).asked([str(tender_id)]) == []


def test_asking_for_a_tender_the_corpus_does_not_hold_yields_nothing():
    assert DetailFetcher(get_settings()).asked([str(uuid.uuid4())]) == []
    # A malformed id is ignored rather than raised: the panel is not a parser.
    assert DetailFetcher(get_settings()).asked(["not-a-uuid"]) == []
