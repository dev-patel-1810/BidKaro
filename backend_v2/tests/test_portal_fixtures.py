"""The parser is pinned to bodies the portal really sent.

``tests/helpers.py`` builds rows from our idea of the feed; these fixtures are
recorded answers, so a field that the portal renames or re-types fails here
rather than in a live run. The listing row and the two refusal bodies were
captured against the production portal (see ``docs/initial_scrapping.md``
§4.7 and §5.6); the detail fixtures beside them were covered earlier.

The listing page is also run through ingestion, so the whole path - response
body, parsed row, stored tender, locator - is asserted in one place.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from app.core.db import SessionLocal
from app.core.settings import get_settings
from app.discovery import detail, feed
from app.discovery.service import DiscoveryService
from app.models.corpus import Tender, TenderLocator

FIXTURES = Path(__file__).parent / "fixtures" / "portal"


def _fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class _Response:
    """Just enough of an httpx response for the refusal reader."""

    def __init__(self, body, status_code: int = 400) -> None:
        self._body = body
        self.status_code = status_code
        self.text = json.dumps(body)

    def json(self):
        return self._body


# --------------------------------------------------------------------------- #
# the listing page
# --------------------------------------------------------------------------- #


def test_a_recorded_listing_page_is_read_field_for_field():
    page = feed.parse_page(_fixture("active-tender-list.json"), offset=0, limit=70)

    assert page.total == 2074
    assert page.rows_seen == 2
    assert page.blank == 0
    assert [notice["tender_id"] for notice in page.notices] == [
        "2026_NPCC_299841_1",
        "2026_ILTD_299784_1",
    ]

    first = page.notices[0]
    assert first["reference_number"] == "NPCC/14/JNV/2026-27/397"
    assert first["title"].startswith("Construction of Phase B")
    # The authority is the portal's own first chain segment; the chain is whole.
    assert first["authority"] == "National Projects Construction Corporation Limited"
    assert first["organisation_chain"] == (
        "National Projects Construction Corporation Limited||"
        "Western Zone (Mumbai) - NPCC"
    )
    assert first["closing_date"] == "29-Dec-2026 03:00 PM"
    assert first["publishing_date"] == "08-Dec-2026 12:15 PM"
    assert first["opening_date"] == "30-Dec-2026 03:30 PM"
    assert first["value"] == "4,31,95,817"
    # The opaque handle the detail endpoint takes, carried but never the identity.
    assert first["work_item_id"] == "eku7JlR3A3yl8T8yuxjgeQ"
    # A row is a table cell, not a notice page: nothing here is a citation.
    assert first["page_text"] == ""
    assert first["verified"] is False
    assert first["sweep"] == {"offset": 0, "row_position": 1}

    # ``showTenderValue: "false"``: the portal is hiding the number, and "NA"
    # is not a value either. Neither may be stored as a figure.
    second = page.notices[1]
    assert second["value"] is None


def test_a_recorded_row_is_stored_as_a_tender():
    page = feed.parse_page(_fixture("active-tender-list.json"), offset=0, limit=70)

    with SessionLocal() as session:
        service = DiscoveryService(session, settings=get_settings())
        tender, created, reason = service.ingest_notice(
            page.notices[0], extracted_from="listing_table"
        )
        assert reason is None
        assert created is True
        assert tender is not None

        stored = session.get(Tender, tender.id)
        assert stored is not None
        # A date-only row is anchored at noon UTC so the calendar day survives
        # an IST display; the detail read is what adds the time of day.
        assert stored.closing_at == datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        assert stored.published_at == datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        assert stored.value_amount == Decimal("43195817")
        assert stored.extracted_from == "listing_table"
        assert stored.source_type == "official_portal"
        assert stored.portal_tender_id == "2026_NPCC_299841_1"
        assert stored.reference == "NPCC/14/JNV/2026-27/397"

        locator = session.query(TenderLocator).filter_by(tender_id=tender.id).one()
        assert locator.portal_work_item_id == "eku7JlR3A3yl8T8yuxjgeQ"
        assert locator.portal_tender_id == "2026_NPCC_299841_1"


def test_a_row_whose_value_is_hidden_stores_no_figure():
    page = feed.parse_page(_fixture("active-tender-list.json"), offset=0, limit=70)

    with SessionLocal() as session:
        service = DiscoveryService(session, settings=get_settings())
        tender, created, reason = service.ingest_notice(
            page.notices[1], extracted_from="listing_table"
        )
        assert reason is None
        assert created is True
        assert tender is not None
        assert tender.value_amount is None


# --------------------------------------------------------------------------- #
# the two refusals
# --------------------------------------------------------------------------- #


def test_a_recorded_limit_reached_body_is_the_meter_not_a_failure():
    refused = feed._refusal(_Response(_fixture("limit-reached.json")), offset=70)

    assert isinstance(refused, feed.LimitReached)
    assert refused.flag == "3"
    assert refused.message == "limit reached"
    assert refused.offset == 70


def test_a_recorded_rejected_answer_is_a_strike():
    refused = feed._refusal(
        _Response(_fixture("captcha-rejected.json")), offset=0
    )

    assert isinstance(refused, feed.AnswerRejected)
    assert refused.flag == "1"
    # The portal names the rejected field; the answer itself is never echoed.
    assert refused.message == "Invalid CAPTCHA"


def test_a_successful_call_is_not_a_refusal():
    body = _fixture("active-tender-list.json")
    assert feed._refusal(_Response(body, status_code=200), offset=0) is None


def test_a_session_without_a_captcha_is_answered_not_struck():
    """Flag 5 is the shape a fresh session gets on its first listing call.

    The body is the one a live run produced (``captcha not found in server
    session``, ``flag "5"``); it is kept beside the other recorded refusals
    because misreading it as a strike stops a pass that only needed a picture.
    """

    refused = feed._refusal(_Response(_fixture("captcha-not-found.json")), offset=0)

    assert isinstance(refused, feed.CaptchaNeeded)
    assert not isinstance(refused, feed.AnswerRejected)
    assert refused.flag == "5"
    assert refused.message == "captcha not found in server session"


# --------------------------------------------------------------------------- #
# the two detail answers
# --------------------------------------------------------------------------- #

WORK_ITEM = "jq2dnBMqPtfqDiSOSfaOQw"


def test_a_recorded_detail_body_is_read_trap_for_trap():
    read = detail.parse_detail(
        _fixture("tender-info-details.json"), work_item_id=WORK_ITEM
    )

    # The handle the listing row carries is the handle the detail answers about,
    # and the tender id is the identity - never the work item.
    assert read.work_item_id == WORK_ITEM
    assert read.portal_tender_id == "2026_BSNL_300427_1"
    assert read.reference == "NIT 82/EET/ECII/CH/2026-27"
    assert read.values["work_title"].startswith("Annual repair mtnce")

    # The detail is the only place the portal states a time of day, and it
    # states it in IST. The listing row's noon placeholder must not win.
    assert read.values["closing_at"].isoformat() == "2026-12-17T15:00:00+05:30"
    assert read.values["published_at"].isoformat() == "2026-12-10T13:30:00+05:30"

    # A numeric pincode and a thousands-separated value are still a pincode and
    # a number: the portal's typing is not the value's type.
    assert read.content["work"]["pincode"] == "600028"
    assert read.values["value_amount"] == Decimal("826107")
    # "NA" is absence everywhere, including a remarks column.
    assert read.content["work"]["remarks"] is None
    assert read.content["work"]["period_of_work_days"] == 365

    # A cover listed with no file name is kept unnamed, never invented.
    names = [file.filename for file in read.files]
    assert "Tendernotice_1.pdf" in names
    assert names.count(None) == 2
    assert any("without a file name" in note for note in read.notes)


def test_a_recorded_view_more_that_defers_is_not_an_empty_qualification():
    read = detail.parse_detail(
        _fixture("tender-info-details.json"), work_item_id=WORK_ITEM
    )
    detail.attach_qualification(
        read, _fixture("tender-info-details-view-more.json")
    )

    # Every block is null, but the portal also says where the criteria are:
    # that is "not stated here", not "this tender asks nothing".
    assert read.qualification_stated is False
    assert read.qualification["refers_to_documents"] is True
    assert read.qualification["pre_qual_details"] == "Please refer Tender documents."
    assert "refers to the tender documents" in read.qualification["reason"]
    assert read.qualification["reason"] in read.notes
