"""A human asks for one known tender's source to be rechecked.

The nightly pass reads a detail once and never again; a recheck is the one
deliberate second read. It is the same free detail call, so it needs no browser
and no captcha. What it must get right is what it does with the answer:
a different tender id is a *new* tender, and a terminated bidding cycle is
recorded only from the portal's own words.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from sqlalchemy import func, select

from app.core.db import SessionLocal
from app.core.settings import get_settings
from app.discovery import handlers
from app.discovery.handlers import handle_refresh_tender
from app.discovery.sweep import FeedSweeper
from app.models.corpus import Tender, TenderLocator
from app.models.workflow import TenderSnapshot
from tests.helpers import FakeDetailPortal, FakeListingPortal, auth_header, feed_row, verify

WORK_ITEM = "jq2dnBMqPtfqDiSOSfaOQw"
TENDER_ID = "2026_BSNL_300427_1"


def _seed() -> uuid.UUID:
    """One tender read from the listing, with the portal's work-item handle."""

    row = feed_row(
        TENDER_ID,
        work_item_id=WORK_ITEM,
        title="Annual repair of trolley mounted generator sets",
        closing="31-Dec-2026 06:00 PM",
    )
    portal = FakeListingPortal([row])
    with portal.session() as session:
        FeedSweeper(get_settings()).sweep(portal=session)
    with SessionLocal() as db:
        return uuid.UUID(str(db.scalar(select(Tender.id))))


def _portal(monkeypatch, portal: FakeDetailPortal) -> None:
    monkeypatch.setattr(handlers, "_portal", lambda _settings: portal.session())


def _context(tender_id: uuid.UUID):
    return SimpleNamespace(
        payload={"tender_id": str(tender_id)},
        run_id=None,
        heartbeat=lambda: None,
    )


def _snapshot_count(tender_id) -> int:
    with SessionLocal() as session:
        return int(
            session.scalar(
                select(func.count(TenderSnapshot.id)).where(
                    TenderSnapshot.tender_id == tender_id
                )
            )
            or 0
        )


def test_refresh_route_queues_one_source_recheck(client, fake_email):
    owner = verify(client, fake_email, email="refresh@example.com")
    headers = auth_header(owner["access_token"])
    tender_id = _seed()

    first = client.post(f"/api/tenders/{tender_id}/refresh", headers=headers)
    assert first.status_code == 202, first.text
    body = first.json()
    assert body["created"] is True
    assert body["job"]["kind"] == "refresh_tender"
    assert body["job"]["company_id"] is None

    again = client.post(f"/api/tenders/{tender_id}/refresh", headers=headers)
    assert again.status_code == 202, again.text
    assert again.json()["created"] is False
    assert again.json()["job"]["id"] == body["job"]["id"]


def test_a_recheck_reads_the_detail_and_stores_the_first_one(monkeypatch):
    tender_id = _seed()
    before = _snapshot_count(tender_id)
    portal = FakeDetailPortal(tender_ids={WORK_ITEM: TENDER_ID})
    _portal(monkeypatch, portal)

    result = handle_refresh_tender(_context(tender_id))

    assert result.state == "done", result.notes
    assert result.metrics["same_tender"] is True
    assert result.metrics["created"] is False
    assert result.metrics["outcome"] == "stored"
    # The call is the free detail one, and it asked about this tender's handle.
    assert [call["workItemId"] for call in portal.detail_calls] == [WORK_ITEM]
    # The detail is a fuller read than the row, so storing it is a recorded
    # change like any other: the row said a date at noon and the detail said a
    # time, and that is what the Changes page shows.
    assert _snapshot_count(tender_id) == before + 1

    with SessionLocal() as session:
        tender = session.get(Tender, tender_id)
        assert tender is not None
        assert tender.extracted_from == "tender_detail"
        locator = session.scalar(
            select(TenderLocator).where(TenderLocator.tender_id == tender_id)
        )
        assert locator is not None
        assert locator.last_verified_at is not None


def test_a_changed_detail_is_stored_and_captured_as_a_change(monkeypatch):
    tender_id = _seed()
    first = FakeDetailPortal(tender_ids={WORK_ITEM: TENDER_ID})
    _portal(monkeypatch, first)
    assert handle_refresh_tender(_context(tender_id)).metrics["outcome"] == "stored"

    before = _snapshot_count(tender_id)
    from tests.helpers import detail_payload

    changed = detail_payload(WORK_ITEM)
    changed["tenderDetails"]["tenderTitle"] = "Annual repair of generator sets (revised)"
    second = FakeDetailPortal(
        detail=changed, tender_ids={WORK_ITEM: TENDER_ID}
    )
    _portal(monkeypatch, second)

    result = handle_refresh_tender(_context(tender_id))

    assert result.state == "done", result.notes
    assert result.metrics["outcome"] == "changed"
    assert result.metrics["changed"] is True
    assert _snapshot_count(tender_id) == before + 1
    with SessionLocal() as session:
        tender = session.get(Tender, tender_id)
        assert tender is not None
        assert "revised" in (tender.work_title or "")


def test_the_same_detail_read_twice_is_reported_as_unchanged(monkeypatch):
    tender_id = _seed()
    _portal(monkeypatch, FakeDetailPortal(tender_ids={WORK_ITEM: TENDER_ID}))
    handle_refresh_tender(_context(tender_id))
    before = _snapshot_count(tender_id)

    _portal(monkeypatch, FakeDetailPortal(tender_ids={WORK_ITEM: TENDER_ID}))
    result = handle_refresh_tender(_context(tender_id))

    assert result.state == "done", result.notes
    assert result.metrics["outcome"] == "unchanged"
    assert _snapshot_count(tender_id) == before


def test_a_different_tender_id_is_reported_and_never_merged(monkeypatch):
    tender_id = _seed()
    portal = FakeDetailPortal(tender_ids={WORK_ITEM: "2026_BSNL_999999_1"})
    _portal(monkeypatch, portal)

    result = handle_refresh_tender(_context(tender_id))

    assert result.state == "partial"
    assert result.metrics["portal_tender_id"] == "2026_BSNL_999999_1"
    assert "new tender" in (result.notes or "")
    with SessionLocal() as session:
        tender = session.get(Tender, tender_id)
        assert tender is not None
        assert tender.extracted_from == "listing_table"
        assert tender.portal_tender_id == TENDER_ID


def test_a_refused_detail_is_reported_and_writes_nothing(monkeypatch):
    tender_id = _seed()
    before = _snapshot_count(tender_id)
    _portal(monkeypatch, FakeDetailPortal(refuse_detail=True))

    result = handle_refresh_tender(_context(tender_id))

    assert result.state == "partial"
    assert _snapshot_count(tender_id) == before
    with SessionLocal() as session:
        assert session.get(Tender, tender_id).extracted_from == "listing_table"


def test_refresh_marks_a_terminated_bidding_cycle(monkeypatch):
    tender_id = _seed()
    before = _snapshot_count(tender_id)
    from tests.helpers import detail_payload

    cancelled = detail_payload(WORK_ITEM)
    cancelled["tenderDetails"]["tenderStatus"] = "Tender has been cancelled"
    _portal(
        monkeypatch,
        FakeDetailPortal(detail=cancelled, tender_ids={WORK_ITEM: TENDER_ID}),
    )

    result = handle_refresh_tender(_context(tender_id))

    assert result.state == "done", result.notes
    assert result.metrics["cycle_state"] == "terminated"
    assert "bidding cycle is terminated" in result.notes
    assert _snapshot_count(tender_id) == before  # nothing new to snapshot

    with SessionLocal() as session:
        from app.schemas.corpus import TenderOut
        from app.services.tender_service import TenderService

        tender = session.get(Tender, tender_id)
        assert tender is not None
        assert tender.cycle_state == "terminated"
        assert "cancelled" in (tender.termination_excerpt or "").lower()
        assert tender.termination_observed_at is not None
        assert (
            TenderOut.model_validate(TenderService(session).out(tender)).cycle_state
            == "terminated"
        )


def test_a_tender_without_a_work_item_handle_says_so(monkeypatch):
    row = feed_row(
        "2026_BSNL_400000_1",
        work_item_id=None,
        title="Annual repair of trolley mounted generator sets",
        closing="31-Dec-2026 06:00 PM",
    )
    row.pop("id", None)
    portal = FakeListingPortal([row])
    with portal.session() as session:
        FeedSweeper(get_settings()).sweep(portal=session)
    with SessionLocal() as db:
        tender_id = uuid.UUID(str(db.scalar(select(Tender.id))))

    detail = FakeDetailPortal()
    _portal(monkeypatch, detail)
    result = handle_refresh_tender(_context(tender_id))

    assert result.state == "partial"
    assert "work-item id" in (result.notes or "")
    assert detail.detail_calls == []
