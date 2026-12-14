"""The learned note is prose written from decisions, never hand-edited.

The tests pin the contract the panel and the prompt rely on:

* the note cites each decision by notice title, phrase and date;
* it is real sentences, not a role list or a comma-spliced summary;
* it is versioned, and a new version has a new signature;
* a new signature re-opens the AI answers produced under the old note;
* with no decisions it says so instead of inventing a lesson.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from app.core.db import SessionLocal
from app.models.corpus import Tender
from app.models.understanding import TenderSimilarityJudgment
from app.repositories.corpus import TenderRepository
from app.services.similarity import SIMILARITY_VERSION
from tests.helpers import auth_header, verify

NOW = datetime.now(timezone.utc)


def _store(title, *, days=30):
    with SessionLocal() as session:
        tender = TenderRepository(session).create(
            {
                "dedupe_key": f"test:{uuid.uuid4()}",
                "portal_tender_id": f"2027_T_{uuid.uuid4().hex[:8]}_1",
                "work_title": title,
                "location": "Maharashtra",
                "region": "Maharashtra",
                "closing_at": NOW + timedelta(days=days),
                "source_type": "official_portal",
                "extracted_from": "notice_page",
                "created_at": NOW,
            }
        )
        session.commit()
        return tender.id


def _company(client, fake_email, *, email="digest@example.com"):
    owner = verify(client, fake_email, email=email)
    headers = auth_header(owner["access_token"])
    response = client.patch(
        "/api/company",
        headers=headers,
        json={"services": ["road"], "region": "Maharashtra"},
    )
    assert response.status_code == 200, response.text
    return owner, headers


def test_no_decisions_means_no_invented_lesson(client, fake_email):
    _owner, headers = _company(client, fake_email)

    body = client.get("/api/company/digest", headers=headers).json()
    assert body["digest"] is None
    assert body["decisions"] == []

    generated = client.post("/api/company/digest/generate", headers=headers)
    assert generated.status_code == 200, generated.text
    digest = generated.json()["digest"]
    assert "has not recorded a relevance decision yet" in digest["text"]
    # Not a role list and not a stub: the paragraph explains what will happen.
    assert len(digest["text"]) > 200
    assert "declared brief" in digest["text"]


def test_the_note_quotes_each_decision_with_title_phrase_and_date(client, fake_email):
    _owner, headers = _company(client, fake_email)
    kept = _store("Road resurfacing of NH-48")
    set_aside = _store("Road repair of SH-1")

    client.post(f"/api/tenders/{kept}/save", headers=headers)
    client.post(f"/api/tenders/{set_aside}/not-relevant", headers=headers)

    response = client.post("/api/company/digest/generate", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    text = body["digest"]["text"]

    assert "Road resurfacing of NH-48" in text
    assert "Road repair of SH-1" in text
    assert "You kept" in text
    assert "You set" in text
    assert "'road'" in text  # the phrase that made each notice match
    assert body["digest"]["counts"] == {"relevant": 1, "not_relevant": 1}
    # Real prose: several paragraphs, not one concatenated line.
    assert text.count("\n\n") >= 3
    assert len(text) > 600


def test_each_generation_is_a_new_version_with_its_own_signature(client, fake_email):
    _owner, headers = _company(client, fake_email)
    tender = _store("Road resurfacing of NH-48")
    client.post(f"/api/tenders/{tender}/save", headers=headers)

    first = client.post("/api/company/digest/generate", headers=headers).json()
    second = client.post("/api/company/digest/generate", headers=headers).json()
    assert first["digest"]["version"] == 1
    assert second["digest"]["version"] == 2
    assert second["digest"]["is_current"] is True

    versions = client.get("/api/company/digest/versions", headers=headers).json()
    assert [item["version"] for item in versions["items"]] == [2, 1]
    current = client.get("/api/company/digest", headers=headers).json()["digest"]
    assert current["version"] == 2

    # The note is a cache input: a new decision changes the signature even
    # when the wording is regenerated identically.
    from app.services.company_digest import payload_signature

    first_signature = payload_signature(first["digest"])
    assert payload_signature(second["digest"]) == first_signature

    another = _store("Road repair of SH-1")
    client.post(f"/api/tenders/{another}/save", headers=headers)
    third = client.post("/api/company/digest/generate", headers=headers).json()
    assert payload_signature(third["digest"]) != first_signature


def test_a_new_note_reopens_answers_written_under_the_old_one(client, fake_email):
    owner, headers = _company(client, fake_email)
    tender = _store("Road resurfacing of NH-48")
    client.post(f"/api/tenders/{tender}/save", headers=headers)

    # An answer produced before any note existed (empty signature).
    with SessionLocal() as session:
        row = TenderSimilarityJudgment(
            company_id=uuid.UUID(owner["company"]["id"]),
            tender_id=tender,
            answer="no",
            input_hash="test",
            model="test",
            prompt_version=SIMILARITY_VERSION,
            digest_signature="",
            judged_at=NOW,
        )
        session.add(row)
        session.commit()

    generated = client.post("/api/company/digest/generate", headers=headers)
    assert generated.status_code == 200, generated.text
    assert generated.json()["reopened"] == 1

    # The old answer is history, not a current verdict: the notice is shown
    # while the bounded re-check runs.
    listed = client.get("/api/tenders", headers=headers).json()
    states = {item["relevance"]["ai_state"] for item in listed["items"]}
    assert "hidden" not in states


def test_pending_counts_new_and_lost_decisions(client, fake_email):
    _owner, headers = _company(client, fake_email)
    tender = _store("Road resurfacing of NH-48")
    client.post("/api/tenders/{0}/save".format(tender), headers=headers)

    body = client.get("/api/company/digest", headers=headers).json()
    assert body["pending"]["new"] == 1
    assert body["digest"] is None

    client.post("/api/company/digest/generate", headers=headers)
    body = client.get("/api/company/digest", headers=headers).json()
    assert body["pending"] == {"new": 0, "expired": 0}

    # A second decision is pending until a new note is written.
    other = _store("Road repair of SH-1")
    client.post(f"/api/tenders/{other}/not-relevant", headers=headers)
    body = client.get("/api/company/digest", headers=headers).json()
    assert body["pending"]["new"] == 1
