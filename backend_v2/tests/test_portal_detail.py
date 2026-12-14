"""Reading the tender detail: what it states, what it does not, and what that means.

The recorded body used here is a real answer from the portal, so these tests pin
the field names and the traps that come with them:

* ``"NA"`` is absence, whether it is in a date, a percentage or a place;
* ``showTenderValue`` is the *string* ``"true"`` in the detail and a boolean in
  the listing, and a false value means the portal is hiding the number;
* ``pincode`` arrives as a number, so it is read as text rather than formatted;
* ``preQualDetails`` can be a pointer to the documents ("Please refer Tender
  documents.") — a pointer is not a criterion;
* a cover document has a code but no file name, and an unnamed file stays
  unnamed.

No network is involved: the fake portal serves the recorded body.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.discovery import detail
from tests.helpers import FakeDetailPortal, detail_payload, qualification_payload

IST = timezone(timedelta(hours=5, minutes=30))

WORK_ITEM = "jq2dnBMqPtfqDiSOSfaOQw"


def _read(payload: dict | None = None) -> detail.DetailRead:
    return detail.parse_detail(payload or detail_payload(), work_item_id=WORK_ITEM)


# -- the shape -------------------------------------------------------------- #


def test_the_identity_is_read_whole_and_the_work_item_is_checked():
    read = _read()

    assert read.work_item_id == WORK_ITEM
    assert read.portal_tender_id == "2026_BSNL_300427_1"
    assert read.reference == "NIT 82/EET/ECII/CH/2026-27"
    assert read.title.startswith("Annual repair mtnce of 15 KVA")
    # The first segment of the chain is how the portal names the buyer.
    assert read.values["authority"] == "Bharat Sanchar Nigam Limited (Govt of India Enterprise)"


def test_a_detail_for_a_different_work_item_is_refused_rather_than_filed():
    payload = detail_payload("some-other-work-item")

    with pytest.raises(detail.DetailMismatch):
        detail.parse_detail(payload, work_item_id=WORK_ITEM)


def test_a_body_without_tender_details_is_unreadable_not_empty():
    with pytest.raises(detail.DetailUnreadable):
        detail.parse_detail({"tenderOtherInfo": {}}, work_item_id=WORK_ITEM)
    with pytest.raises(detail.DetailUnreadable):
        detail.parse_detail(["not", "a", "detail"], work_item_id=WORK_ITEM)


# -- the values the corpus stores ------------------------------------------- #


def test_the_detail_fills_the_columns_it_has_and_nothing_else():
    values = _read().values

    assert values["value_amount"] == Decimal("826107")
    assert values["location"] == "RK nagar Chennai"
    assert values["region"] == "RK nagar Chennai"
    assert values["work_type"] == "Electrical Works"
    assert values["closing_at"] == datetime(2026, 12, 17, 15, 0, tzinfo=IST)
    assert values["published_at"] == datetime(2026, 12, 10, 13, 30, tzinfo=IST)
    # Only real columns: a key with no column would be silently dropped by
    # setattr and read as "the portal said nothing".
    assert set(values) == {
        "work_title",
        "reference",
        "authority",
        "organisation_chain",
        "location",
        "region",
        "value_amount",
        "closing_at",
        "published_at",
        "work_type",
    }


def test_the_deadline_is_the_bid_submission_end_and_not_the_document_sale_end():
    """Both are 17-Dec here, so the label is what is under test."""

    payload = detail_payload()
    payload["tenderOtherInfo"]["tenderCriticalDates"]["docSaleEndDate"] = "11-Dec-2026 11:00 AM"

    read = detail.parse_detail(payload, work_item_id=WORK_ITEM)

    assert read.values["closing_at"] == datetime(2026, 12, 17, 15, 0, tzinfo=IST)


def test_a_hidden_value_is_no_value_and_is_said_so():
    payload = detail_payload()
    work = payload["tenderOtherInfo"]["tenderWorkItemDetails"]
    work["showTenderValue"] = "false"

    read = detail.parse_detail(payload, work_item_id=WORK_ITEM)

    assert read.values["value_amount"] is None
    assert any("hides the tender value" in note for note in read.notes)


def test_a_zero_value_is_no_value():
    payload = detail_payload()
    payload["tenderOtherInfo"]["tenderWorkItemDetails"]["tenderValue"] = "0"

    assert detail.parse_detail(payload, work_item_id=WORK_ITEM).values["value_amount"] is None


def test_na_is_absence_in_every_field_that_uses_it():
    assert detail.stated("NA") is None
    assert detail.stated(" n/a ") is None
    assert detail.stated("Not Applicable") is None
    assert detail.stated("Chennai") == "Chennai"

    read = _read()
    work = read.content["work"]
    # ``remarks`` and the pre-bid meeting place are both "NA" in the recorded body.
    assert work["remarks"] is None
    assert read.content["dates"]["pre_bid_meeting"] is None
    # A percentage of "NA" is no percentage, not zero percent.
    assert read.content["emd"]["percentage"] is None


def test_a_pincode_is_read_as_text_so_a_leading_zero_survives():
    payload = detail_payload()
    payload["tenderOtherInfo"]["tenderWorkItemDetails"]["pincode"] = "060028"

    assert detail.parse_detail(payload, work_item_id=WORK_ITEM).content["work"]["pincode"] == "060028"


def test_a_string_true_and_a_boolean_true_both_read_as_true():
    assert detail.flag("true") is True
    assert detail.flag(True) is True
    assert detail.flag("Yes") is True
    assert detail.flag("false") is False
    assert detail.flag(False) is False
    assert detail.flag("No") is False
    assert detail.flag(None) is None


# -- the dates -------------------------------------------------------------- #


def test_a_portal_timestamp_is_an_instant_in_ist():
    assert detail.when("10-Dec-2026 01:30 PM") == datetime(2026, 12, 10, 13, 30, tzinfo=IST)
    assert detail.when("10-Dec-2026 12:30 AM") == datetime(2026, 12, 10, 0, 30, tzinfo=IST)
    assert detail.when("10-Dec-2026 12:30 PM") == datetime(2026, 12, 10, 12, 30, tzinfo=IST)
    # A bare date is midnight, which is what the portal means by a date.
    assert detail.when("10-Dec-2026") == datetime(2026, 12, 10, 0, 0, tzinfo=IST)
    assert detail.when("NA") is None
    assert detail.when("") is None


def test_the_detail_states_every_date_the_row_never_showed():
    dates = _read().content["dates"]

    assert dates["document_sale_end"] == datetime(2026, 12, 17, 15, 0, tzinfo=IST)
    assert dates["clarification_end"] == datetime(2026, 12, 17, 15, 0, tzinfo=IST)
    assert dates["bid_opening"] == datetime(2026, 12, 18, 15, 30, tzinfo=IST)
    assert dates["bid_submission_end"] == datetime(2026, 12, 17, 15, 0, tzinfo=IST)


# -- the money -------------------------------------------------------------- #


def test_the_fee_and_the_emd_are_read_with_their_own_terms():
    content = _read().content

    assert content["fees"]["tender_fee"] == Decimal("590")
    assert content["fees"]["payable_to"] == "BSNL Chennai Telephones"
    assert content["fees"]["exemption_allowed"] is False
    assert content["emd"]["amount"] == Decimal("16522")
    assert content["emd"]["fee_type"] == "fixed"
    assert content["emd"]["bank_guarantee_required"] is False
    # Offline payment instruments are named by the portal, not assumed.
    assert "Demand Draft" in content["payment_instruments"]


# -- the files -------------------------------------------------------------- #


def test_every_document_the_portal_lists_is_kept_with_the_code_a_download_needs():
    read = _read()
    by_code = {file.doc_code: file for file in read.files}

    nit = by_code["e1UzfmsxHdjyHiQYdnORdA"]
    assert nit.filename == "Tendernotice_1.pdf"
    assert nit.doc_type == ".pdf"
    assert nit.source == "nit"
    assert nit.size_kb == 335.29
    assert nit.signer == "SINDHU NELLIPPILLIL PADMANABHAN"

    boq = by_code["jjm3xsMmfZDY66yqza_1Gg"]
    assert boq.filename == "BOQ_349732.xls"
    assert boq.source == "work_item"
    assert boq.zip_name == "work_349732.zip"

    assert read.file_count == 4
    assert {file.source for file in read.files} == {"nit", "work_item", "cover"}


def test_a_cover_document_keeps_its_code_and_stays_unnamed():
    read = _read()
    cover_files = [file for file in read.files if file.source == "cover"]

    assert len(cover_files) == 2
    assert all(file.filename is None for file in cover_files)
    assert [file.cover_no for file in cover_files] == [1, 2]
    assert [file.cover_type for file in cover_files] == ["Fee/PreQual/Technical", "Finance"]
    assert any("without a file name" in note for note in read.notes)


def test_a_document_with_no_code_is_not_offered_because_it_cannot_be_asked_for():
    payload = detail_payload()
    payload["tenderOtherInfo"]["nitDocuments"].append(
        {"documentName": "orphan.pdf", "docType": ".pdf"}
    )

    read = detail.parse_detail(payload, work_item_id=WORK_ITEM)

    assert all(file.filename != "orphan.pdf" for file in read.files)


def test_the_same_file_named_twice_is_stored_once():
    payload = detail_payload()
    duplicate = dict(payload["tenderOtherInfo"]["nitDocuments"][0])
    payload["tenderOtherInfo"]["nitDocuments"].append(duplicate)

    read = detail.parse_detail(payload, work_item_id=WORK_ITEM)

    codes = [file.doc_code for file in read.files]
    assert len(codes) == len(set(codes))


def test_the_covers_are_the_portals_own_expected_document_list():
    covers = _read().covers

    assert [cover.cover_no for cover in covers] == [1, 2]
    assert covers[0].cover_type == "Fee/PreQual/Technical"
    assert covers[0].doc_type == ".pdf"
    assert covers[1].doc_type == ".xls"


# -- the qualification half ------------------------------------------------- #


def test_a_prequalification_that_refers_to_the_documents_is_not_a_criterion():
    read = _read()
    detail.attach_qualification(read, qualification_payload())

    assert read.qualification_stated is False
    assert read.qualification["refers_to_documents"] is True
    assert "refer" in read.qualification["reason"]
    assert any("no qualification" in note or "refers to the tender documents" in note
               for note in read.notes)


def test_empty_qualification_blocks_without_a_deferral_are_still_not_stated():
    read = _read()
    # No pointer to the documents either: the portal simply left it blank.
    read.content["work"]["pre_qual_details"] = None
    payload = qualification_payload()

    detail.attach_qualification(read, payload)

    assert read.qualification_stated is False
    assert "empty" in read.qualification["reason"]


def test_a_filled_qualification_block_is_stated_and_quoted_verbatim():
    read = _read()
    turnover = {"turnoverAmount": "50000000", "year": "2026"}
    payload = qualification_payload()
    payload["requiredTurnoverDetails"] = turnover

    detail.attach_qualification(read, payload)

    assert read.qualification_stated is True
    assert read.qualification["turnover"] == turnover
    assert read.qualification["reason"] is None


# -- the calls -------------------------------------------------------------- #


def test_both_calls_are_made_by_work_item_id_and_no_captcha_is_sent():
    portal = FakeDetailPortal()
    with portal.session() as session:
        read = detail.fetch(session, WORK_ITEM)

    assert portal.detail_calls == [{"path": detail.DETAIL_PATH, "workItemId": WORK_ITEM}]
    assert all("captcha" not in call for call in portal.calls)
    assert read.qualification is not None


def test_a_refused_qualification_does_not_cost_the_tender_content():
    """The content is the tender; qualification is a half a tender may not have."""

    portal = FakeDetailPortal(refuse_more=True)
    with portal.session() as session:
        read = detail.fetch(session, WORK_ITEM)

    assert read.values["value_amount"] == Decimal("826107")
    assert read.qualification is None
    assert read.qualification_stated is False
    assert any("qualification call did not answer" in note for note in read.notes)


def test_a_refused_detail_call_is_typed_so_the_caller_can_answer_it():
    portal = FakeDetailPortal(refuse_detail=True)
    with portal.session() as session:
        with pytest.raises(detail.DetailLimited):
            detail.fetch(session, WORK_ITEM)


def test_the_detail_module_does_not_import_a_browser():
    import ast
    import pathlib

    tree = ast.parse(
        pathlib.Path(detail.__file__).read_text(encoding="utf-8")
    )
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    assert "playwright" not in imported
    assert "selenium" not in imported
