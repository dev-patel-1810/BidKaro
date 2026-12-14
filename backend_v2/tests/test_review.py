"""The internal review surface is real, removable and honest about what it does.

The tests pin the three questions the tabs ask, the one action that teaches the
matcher ("relevant because ..."), and the refusal that keeps a reviewer from
inventing wording the notice never used. They also pin the switch: a shipped
build answers 404 for every route.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from app.core.db import SessionLocal
from app.core.settings import get_settings
from app.models.understanding import TenderSimilarityJudgment
from app.repositories.corpus import TenderRepository
from app.services.similarity import SIMILARITY_VERSION
from tests.helpers import auth_header, verify

NOW = datetime.now(timezone.utc)


def _store(title, *, location="Kerala", days=30):
    with SessionLocal() as session:
        tender = TenderRepository(session).create(
            {
                "dedupe_key": f"test:{uuid.uuid4()}",
                "portal_tender_id": f"2027_T_{uuid.uuid4().hex[:8]}_1",
                "work_title": title,
                "location": location,
                "region": location,
                "closing_at": NOW + timedelta(days=days),
                "source_type": "official_portal",
                "extracted_from": "notice_page",
                "created_at": NOW,
            }
        )
        session.commit()
        return tender.id


def _company(client, fake_email, *, email="review@example.com", **profile):
    owner = verify(client, fake_email, email=email)
    headers = auth_header(owner["access_token"])
    body = {"region": "Maharashtra"}
    body.update(profile or {"services": ["road"]})
    response = client.patch("/api/company", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return owner, headers


class _review_on:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch

    def __enter__(self):
        self.monkeypatch.setenv("FEATURES_REVIEW", "true")
        get_settings.cache_clear()
        return self

    def __exit__(self, *exc):
        # Undo before clearing: clearing while the flag is still set would cache
        # a settings object that leaves the surface on for every later test.
        self.monkeypatch.delenv("FEATURES_REVIEW", raising=False)
        get_settings.cache_clear()


def test_every_review_route_is_absent_unless_the_flag_is_on(
    client, fake_email, monkeypatch
):
    # Pin the switch rather than inherit it: a developer who turns the surface
    # on in `.env` to look at it must not turn this test red.
    monkeypatch.setenv("FEATURES_REVIEW", "false")
    get_settings.cache_clear()
    try:
        _owner, headers = _company(client, fake_email)
        assert client.get("/api/review/status", headers=headers).status_code == 404
        assert client.get("/api/review", headers=headers).status_code == 404
        tender = _store("Road resurfacing of NH-48")
        assert (
            client.post(
                f"/api/review/{tender}/not-relevant", headers=headers, json={}
            ).status_code
            == 404
        )
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_a_gate_rejection_that_mentions_the_company_word_is_listed(
    client, fake_email, monkeypatch
):
    _owner, headers = _company(client, fake_email)
    # "Road" appears only inside the buyer's name, so the gate correctly says
    # this is not road work. The row still mentions the company's word, which
    # is exactly what makes it worth a human look: a real false negative would
    # look the same, and an unrelated notice would not be in this tab at all.
    tender = _store("Supply of uniforms to the Road Transport Office")
    unrelated = _store("Supply of office furniture")

    with _review_on(monkeypatch):
        status = client.get("/api/review/status", headers=headers)
        assert status.status_code == 200, status.text
        assert status.json()["enabled"] is True

        body = client.get("/api/review?tab=rejected_rules", headers=headers).json()
        ids = [item["id"] for item in body["items"]]
        assert ids == [str(tender)]
        assert body["counts"]["rejected_rules"] == 1
        assert str(unrelated) not in ids
        assert body["items"][0]["rules_bucket"] == "hidden"


def test_relevant_because_names_the_missing_phrase_and_proves_it(
    client, fake_email, monkeypatch
):
    _owner, headers = _company(client, fake_email)
    tender = _store("Supply of uniforms to the Road Transport Office")

    with _review_on(monkeypatch):
        refused = client.post(
            f"/api/review/{tender}/relevant",
            headers=headers,
            json={"phrase": "document scanning"},
        )
        assert refused.status_code == 422, refused.text
        assert "does not appear" in refused.text

        empty = client.post(
            f"/api/review/{tender}/relevant", headers=headers, json={"phrase": " "}
        )
        assert empty.status_code == 422

        accepted = client.post(
            f"/api/review/{tender}/relevant",
            headers=headers,
            json={"phrase": "Supply of uniforms"},
        )
        assert accepted.status_code == 200, accepted.text
        body = accepted.json()
        assert body["phrase"] == "Supply of uniforms"
        assert body["brief"]["version"] >= 1
        adjacent = [term.casefold() for term in body["terms"]["adjacent"]]
        assert "supply of uniforms" in adjacent

    # The phrase is now declared work: the notice is no longer a rejection.
    listed = client.get("/api/tenders", headers=headers).json()
    assert str(tender) in [item["id"] for item in listed["items"]]

    digest = client.get("/api/company/digest", headers=headers).json()
    assert digest["pending"]["new"] == 1
    assert any(decision["tender_id"] == str(tender) for decision in digest["decisions"])


def test_rejected_ai_and_pending_tabs_split_by_the_answer(
    client, fake_email, monkeypatch
):
    owner, headers = _company(
        client, fake_email, email="review2@example.com", keywords=["AMC"]
    )
    hidden = _store("AMC for lifts and elevators", location="Maharashtra")
    waiting = _store("AMC for air conditioners", location="Maharashtra")

    with SessionLocal() as session:
        session.add(
            TenderSimilarityJudgment(
                company_id=uuid.UUID(owner["company"]["id"]),
                tender_id=hidden,
                input_hash="test",
                answer="no",
                model="test",
                prompt_version=SIMILARITY_VERSION,
                digest_signature="",
                judged_at=NOW,
            )
        )
        session.commit()

    with _review_on(monkeypatch):
        rejected = client.get(
            "/api/review?tab=rejected_ai", headers=headers
        ).json()
        assert [item["id"] for item in rejected["items"]] == [str(hidden)]
        assert rejected["items"][0]["ai_state"] == "hidden"

        pending = client.get("/api/review?tab=pending", headers=headers).json()
        assert str(waiting) in [item["id"] for item in pending["items"]]
        assert str(hidden) not in [item["id"] for item in pending["items"]]

        # Confirming the rejection dismisses the row and records the decision.
        confirmed = client.post(
            f"/api/review/{hidden}/not-relevant",
            headers=headers,
            json={"phrase": "AMC for lifts"},
        )
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["dismissed"] is True

    everything = client.get(
        "/api/tenders",
        headers=headers,
        params={"include_dismissed": True, "include_hidden": True},
    ).json()
    assert str(hidden) in [item["id"] for item in everything["items"]]


def test_the_whole_corpus_audit_is_gated_and_proves_its_invariants(
    client, fake_email, monkeypatch
):
    # Pin the switch off first so a developer's `.env` cannot make the gate
    # look broken. `_review_on` flips it on for the audit itself.
    monkeypatch.setenv("FEATURES_REVIEW", "false")
    get_settings.cache_clear()
    _owner, headers = _company(client, fake_email)

    assert client.get("/api/review/audit", headers=headers).status_code == 404

    _store("Supply of uniforms to the Road Transport Office")
    with _review_on(monkeypatch):
        response = client.get("/api/review/audit?examples=2", headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["funnel"]["corpus_total"] == 1
        assert body["funnel"]["open"] == 1
        # The two proofs a false negative would break.
        assert body["prefilter"]["lost"] == 0
        assert body["ai"]["hidden_with_yes"] == 0
        assert body["brief"]["counts"]["adjacent"] >= 1
