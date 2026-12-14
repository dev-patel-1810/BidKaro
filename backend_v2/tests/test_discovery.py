"""Ingestion, the listing gate and the run/sweep endpoints.

The portal read itself lives in ``test_portal_feed.py`` (what a listing page
means) and ``test_portal_sweep_feed.py`` (what the sweep stores). What is left
here is the part that is not about the portal: one row becomes one global
tender, a repeat read never empties a field, and the gate that decides which
rows a company is shown.
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import func, select

from app.core.db import SessionLocal
from app.discovery.service import DiscoveryService, dedupe_key_for
from app.models.corpus import DiscoveryCandidate, Tender, TenderLocator
from app.repositories.work import RunRepository
from tests.helpers import auth_header, verify

PROFILE = {
    "products_services": ["road"],
    "sectors": ["roads"],
    "preferences": {
        "keywords": ["road"],
        "sectors": ["roads"],
        "regions": ["Maharashtra"],
    },
    "regions": ["Maharashtra"],
}

NOTICE_TEXT = "\n".join(
    [
        "Tender ID 2027_NHAI_123456_1",
        "Tender Reference Number NHAI/2027/1",
        "Bid Submission End Date 31-Dec-2027 05:00 PM",
        "Published Date 01-Oct-2027",
        "Bid Opening Date 01-Jan-2028 11:00 AM",
        "Location Maharashtra",
        "Tender Value in Rs 12,34,56,789",
        "Bid Validity(Days) 120",
        "Organisation Chain National Highways Authority of India||"
        "Ministry of Road Transport and Highways",
        "Construction of four lane road on NH-48.",
    ]
)


def _notice(**overrides):
    notice = {
        "title": "Construction of four lane road on NH-48",
        "notice_url": "https://etenders.gov.in/eprocure/app?tenderId=A",
        "listing_url": "https://etenders.gov.in/eprocure/app?list=1",
        "page_text": NOTICE_TEXT,
        "authority": "National Highways Authority of India",
        "organisation_chain": "National Highways Authority of India||"
        "Ministry of Road Transport and Highways",
        "tender_id": "2027_NHAI_123456_1",
        "reference_number": "NHAI/2027/1",
        "closing_date": "31-Dec-2027 05:00 PM",
        "publishing_date": "01-Oct-2027",
        "opening_date": "01-Jan-2028 11:00 AM",
        "location": "Maharashtra",
        "value": "12,34,56,789",
        "bid_validity": "120",
        "document_links": [],
        "extracted_evidence": {"authority": "National Highways Authority of India"},
    }
    notice.update(overrides)
    return notice


def _hospital_notice(**overrides):
    text = (
        "Tender ID 2027_MOH_999999_1\n"
        "Tender Reference Number MOH/2027/9\n"
        "Bid Submission End Date 31-Dec-2027 05:00 PM\n"
        "Published Date 01-Oct-2027\n"
        "Location Maharashtra\n"
        "Housekeeping and cleaning of a district hospital.\n"
    )
    notice = _notice(
        title="Housekeeping and cleaning of a district hospital",
        notice_url="https://etenders.gov.in/eprocure/app?tenderId=B",
        page_text=text,
        authority="Public Health Department",
        organisation_chain="Public Health Department||Government of Maharashtra",
        tender_id="2027_MOH_999999_1",
        reference_number="MOH/2027/9",
    )
    notice.update(overrides)
    return notice


def test_dedupe_key_uses_identity_and_never_dates():
    first = dedupe_key_for(
        portal_code="cppp",
        portal_tender_id="2027_NHAI_123456_1",
        reference="NHAI/2027/1",
        work_title="Construction of four lane road",
        organisation="NHAI",
    )
    second = dedupe_key_for(
        portal_code="cppp",
        portal_tender_id="2027_NHAI_123456_1",
        reference="something else",
        work_title="A corrected title",
        organisation="Another authority",
    )
    assert first == second
    # A different portal id is a different tender.
    assert (
        first
        != dedupe_key_for(
            portal_code="cppp",
            portal_tender_id="2027_NHAI_123456_2",
            reference=None,
            work_title=None,
            organisation=None,
        )
    )


def test_ingest_is_idempotent_and_never_empties_a_field():
    with SessionLocal() as session:
        run = RunRepository(session).start(kind="sweep_portal")
        service = DiscoveryService(session, settings=_settings())
        tender, created, reason = service.ingest_notice(_notice(), run_id=run.id)
        assert reason is None
        assert created is True
        assert tender is not None
        first_id = tender.id
        assert tender.closing_at.date() == date(2027, 12, 31)

        # A second read that omits the value and location must not erase them.
        sparse = _notice(value=None, location=None, closing_date="30-Dec-2027 05:00 PM")
        again, created_again, reason_again = service.ingest_notice(sparse)
        assert reason_again is None
        assert created_again is False
        assert again is not None
        assert again.id == first_id
        assert str(again.value_amount) == "123456789"
        assert again.location == "Maharashtra"
        # A stated closing date replaces the old one.
        assert again.closing_at.date() == date(2027, 12, 30)

        count = session.scalar(select(func.count(Tender.id)))
        assert count == 1
        locator = session.scalar(select(TenderLocator))
        assert locator is not None
        assert locator.tender_id == first_id
        assert locator.portal_tender_id == "2027_NHAI_123456_1"
        assert locator.published_on == date(2027, 10, 1)
        candidates = list(session.scalars(select(DiscoveryCandidate)).all())
        assert candidates
        assert {row.outcome for row in candidates} == {"stored"}


def test_ingest_rejects_a_listing_or_a_missing_closing_date():
    with SessionLocal() as session:
        service = DiscoveryService(session, settings=_settings())
        listing, created, reason = service.ingest_notice(
            _notice(title="Latest tenders in Maharashtra", tender_id=None)
        )
        assert listing is None
        assert created is False
        assert reason and "category" in reason.lower()

        no_date, created, reason = service.ingest_notice(
            _notice(closing_date="", tender_id="2027_NHAI_2")
        )
        assert no_date is None
        assert created is False
        assert reason and "closing" in reason.lower()
        assert session.scalar(select(func.count(Tender.id))) == 0


def test_the_sweep_routes_start_status_and_cancel_a_listing_sweep(
    client, fake_email
):
    owner = verify(client, fake_email, email="sweeper@example.com")
    headers = auth_header(owner["access_token"])
    profile = client.patch(
        "/api/company",
        headers=headers,
        json={"services": ["road"], "region": "Maharashtra"},
    )
    assert profile.status_code == 200, profile.text

    started = client.post("/api/discovery/sweeps", headers=headers)
    assert started.status_code == 202, started.text
    body = started.json()
    assert body["created"] is True
    assert body["job"]["kind"] == "sweep_portal"

    # One sweep per company: a second press returns the same job.
    again = client.post("/api/discovery/sweeps", headers=headers)
    assert again.status_code == 202, again.text
    assert again.json()["created"] is False
    assert again.json()["job"]["id"] == body["job"]["id"]

    # The sweep is visible on the status the Discover page already reads.
    status = client.get("/api/discovery/status", headers=headers)
    assert status.status_code == 200, status.text
    sweep = status.json()["sweep"]
    assert sweep["last_sweep"]["id"] == body["job"]["id"]
    assert sweep["caps"]["interval_hours"] >= 1

    # A pass is counted in pages now, and the page shows that unit.
    assert status.json()["caps"]["page_size"] >= 1
    assert "max_notices" not in status.json()["caps"]

    # The old run endpoints are the same job: pressing them while a sweep is
    # live returns that sweep instead of starting a second portal client.
    alias = client.post("/api/discovery/runs", headers=headers)
    assert alias.status_code == 202, alias.text
    assert alias.json()["created"] is False
    assert alias.json()["job"]["id"] == body["job"]["id"]

    cancelled = client.post(
        f"/api/discovery/sweeps/{body['job']['id']}/cancel", headers=headers
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["state"] == "cancelled"


def test_discovery_routes_start_and_cancel_a_global_run(client, fake_email):
    owner = verify(client, fake_email, email="discover@example.com")
    headers = auth_header(owner["access_token"])
    profile = client.patch(
        "/api/company",
        headers=headers,
        json={"services": ["road"], "region": "Maharashtra"},
    )
    assert profile.status_code == 200, profile.text

    status = client.get("/api/discovery/status", headers=headers)
    assert status.status_code == 200, status.text
    body = status.json()
    assert body["enabled"] is True
    assert body["caps"]["page_size"] >= 1

    started = client.post("/api/discovery/runs", headers=headers)
    assert started.status_code == 202, started.text
    first = started.json()
    assert first["created"] is True
    # A run is a sweep: the portal has one way to be read.
    assert first["job"]["kind"] == "sweep_portal"

    # One run at a time: a second press returns the same live job.
    again = client.post("/api/discovery/runs", headers=headers)
    assert again.status_code == 202, again.text
    assert again.json()["created"] is False
    assert again.json()["job"]["id"] == first["job"]["id"]

    run_id = first["job"]["id"]
    detail = client.get(f"/api/discovery/runs/{run_id}", headers=headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["kind"] == "sweep_portal"

    listed = client.get("/api/discovery/runs", headers=headers)
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["items"]] == [run_id]

    cancelled = client.post(f"/api/discovery/runs/{run_id}/cancel", headers=headers)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["state"] == "cancelled"

    sources = client.get("/api/discovery/sources", headers=headers)
    assert sources.status_code == 200, sources.text
    assert sources.json()["items"] == []


def test_sources_describe_the_portal_the_corpus_came_from():
    """The feed reads one listing endpoint, so a source is a portal, not a page."""

    with SessionLocal() as session:
        service = DiscoveryService(session, settings=_settings())
        service.ingest_notice(_notice())
        service.ingest_notice(_hospital_notice())
        session.commit()

        sources = service.list_sources()

    assert len(sources) == 1
    source = sources[0]
    # The address is the portal we actually read, not the dead JSP host.
    assert source["url"] == _settings().portal_base_url
    assert source["name"] == "Central Public Procurement Portal"
    assert source["seen_count"] == 2
    assert source["last_seen_at"] is not None


def test_listing_gate_is_per_company_and_saved_rows_stay_visible(client, fake_email):
    owner = verify(client, fake_email, email="listing@example.com")
    headers = auth_header(owner["access_token"])
    profile = client.patch(
        "/api/company",
        headers=headers,
        json={"services": ["road"], "region": "Maharashtra"},
    )
    assert profile.status_code == 200, profile.text

    with SessionLocal() as session:
        service = DiscoveryService(session, settings=_settings())
        road, _, _ = service.ingest_notice(_notice())
        hospital, _, _ = service.ingest_notice(_hospital_notice())
        assert road is not None and hospital is not None
        road_id = str(road.id)
        hospital_id = str(hospital.id)

    listed = client.get("/api/tenders", headers=headers)
    assert listed.status_code == 200, listed.text
    ids = [item["id"] for item in listed.json()["items"]]
    assert road_id in ids
    assert hospital_id not in ids

    # Saving is an explicit judgement: it stays visible even though the work
    # does not match the profile.
    saved = client.post(f"/api/tenders/{hospital_id}/save", headers=headers)
    assert saved.status_code == 200, saved.text
    listed = client.get("/api/tenders", headers=headers)
    ids = [item["id"] for item in listed.json()["items"]]
    assert hospital_id in ids
    only_saved = client.get("/api/tenders?saved=true", headers=headers)
    assert [item["id"] for item in only_saved.json()["items"]] == [hospital_id]

    dismissed = client.post(f"/api/tenders/{hospital_id}/dismiss", headers=headers)
    assert dismissed.status_code == 200, dismissed.text
    listed = client.get("/api/tenders", headers=headers)
    assert hospital_id not in [item["id"] for item in listed.json()["items"]]

    with_dismissed = client.get(
        "/api/tenders?include_dismissed=true", headers=headers
    )
    assert hospital_id in [item["id"] for item in with_dismissed.json()["items"]]


def _settings():
    from app.core.settings import get_settings

    return get_settings()
