"""The stored detail as the app reads it.

The endpoint answers three questions a card needs and must never blur:

* has the portal been asked yet (``stored``)?
* did it state qualification criteria, or does it point at the documents?
* which files does the tender have, by the code a download would take?

The files are the portal's list, not documents this system holds, so a tender
can show its paperwork before any file has been fetched.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from app.core.db import SessionLocal
from app.core.settings import get_settings
from app.discovery.detail_fetch import DetailFetcher
from app.discovery.sweep import FeedSweeper
from app.models.corpus import Tender
from app.models.work import Job
from tests.helpers import (
    FakeDetailPortal,
    FakeListingPortal,
    auth_header,
    feed_row,
    verify,
)

WORK_ITEM = "jq2dnBMqPtfqDiSOSfaOQw"
TENDER_ID = "2026_BSNL_300427_1"


def _auth(client, fake_email, *, email: str = "detail@example.com") -> dict[str, str]:
    tokens = verify(client, fake_email, email=email)
    return auth_header(tokens["access_token"])


def _seed() -> str:
    portal = FakeListingPortal(
        [feed_row(TENDER_ID, work_item_id=WORK_ITEM, title="Repair of generator sets")]
    )
    with portal.session() as session:
        FeedSweeper(get_settings()).sweep(portal=session)
    with SessionLocal() as db:
        return str(db.scalar(select(Tender.id)))


def _fetch(tender_id: str) -> None:
    with FakeDetailPortal().session() as session:
        DetailFetcher(get_settings()).fetch(uuid.UUID(tender_id), portal=session)


def test_the_detail_endpoint_needs_a_session(client):
    tender_id = _seed()

    assert client.get(f"/api/tenders/{tender_id}/detail").status_code == 401


def test_a_tender_the_portal_has_not_been_asked_about_says_so(client, fake_email):
    headers = _auth(client, fake_email)
    tender_id = _seed()

    response = client.get(f"/api/tenders/{tender_id}/detail", headers=headers)

    assert response.status_code == 200
    body = response.json()
    # "Not asked yet" is not "the portal stated nothing".
    assert body["stored"] is False
    assert body["content"] is None
    assert body["files"] == []
    assert body["fetched_at"] is None


def test_the_stored_detail_is_served_with_its_files_and_its_gap(client, fake_email):
    headers = _auth(client, fake_email)
    tender_id = _seed()
    _fetch(tender_id)

    body = client.get(f"/api/tenders/{tender_id}/detail", headers=headers).json()

    assert body["stored"] is True
    assert body["fetched_at"] is not None
    assert body["content"]["work"]["product_category"] == "Electrical Works"
    assert body["content"]["fees"]["payable_to"] == "BSNL Chennai Telephones"
    # An instant is stored as an ISO string in the JSON evidence.
    assert body["content"]["dates"]["bid_submission_end"].startswith("2026-12-17")
    # The recorded tender defers qualification to its own documents.
    assert body["qualification_stated"] is False
    assert body["qualification"]["refers_to_documents"] is True

    assert body["file_count"] == 4
    named = [file for file in body["files"] if file["filename"]]
    assert {file["filename"] for file in named} == {
        "Tendernotice_1.pdf",
        "BOQ_349732.xls",
    }
    nit = next(file for file in named if file["doc_type"] == ".pdf")
    assert nit["doc_code"]
    assert nit["signer"]
    # A cover document is listed with a code and no name.
    assert any(file["filename"] is None and file["doc_code"] for file in body["files"])


def test_an_unknown_tender_is_a_404(client, fake_email):
    headers = _auth(client, fake_email)

    response = client.get(f"/api/tenders/{uuid.uuid4()}/detail", headers=headers)

    assert response.status_code == 404


def test_asking_for_one_tenders_detail_queues_only_that_tender(client, fake_email):
    """The Overview's "Read detail" button aims the same bounded pass.

    It must not queue a corpus-wide pass: the person asked about one tender, and
    that is the whole of what the job may read.
    """

    from app.services.job_registry import register_handler

    headers = _auth(client, fake_email, email="ask@example.com")
    tender_id = _seed()
    register_handler("fetch_tender_details", lambda context: None)

    response = client.post(f"/api/tenders/{tender_id}/detail", headers=headers)

    assert response.status_code == 202
    body = response.json()
    assert body["queued"] is True
    with SessionLocal() as db:
        job = db.scalar(select(Job).where(Job.kind == "fetch_tender_details"))
    assert job is not None
    assert job.payload["tender_ids"] == [tender_id]


def test_the_detail_route_needs_a_session(client):
    tender_id = _seed()

    assert client.post(f"/api/tenders/{tender_id}/detail").status_code == 401
