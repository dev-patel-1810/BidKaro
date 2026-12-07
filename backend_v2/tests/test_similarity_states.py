"""The AI layer's five states, and what each one does to a rules verdict.

The model never rewrites the rules verdict. It gets a state on top of it, and
the state decides visibility:

* ``not_needed`` - the rules already matched a whole core phrase;
* ``pending``    - shown, waiting for a check or because the model could not tell;
* ``kept``       - confirmed; the evidence hierarchy sets the rung;
* ``hidden``     - a current, unambiguous "no" removes the row from the list;
* ``parked``     - a "no" against a whole core phrase is a human decision.

These tests pin the boundary that matters most: an unknown answer never hides a
row, and a model "no" never overrules a full phrase silently.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.services.similarity import (
    AI_STATE_HIDDEN,
    AI_STATE_KEPT,
    AI_STATE_NOT_NEEDED,
    AI_STATE_PARKED,
    AI_STATE_PENDING,
    SIMILARITY_VERSION,
    adjust_verdict,
    ai_state_for,
)


def _judgment(
    answer: str,
    *,
    match_type: str = "no_evidence",
    needs_confirmation: bool = False,
    prompt_version: str = SIMILARITY_VERSION,
    evidence: str = "some notice line",
    company_evidence: str = "",
    capabilities: list | None = None,
):
    return SimpleNamespace(
        answer=answer,
        match_type=match_type,
        needs_confirmation=needs_confirmation,
        prompt_version=prompt_version,
        tender_evidence=evidence,
        anchor_text=evidence,
        company_evidence=company_evidence,
        matched_capability_ids=capabilities or [],
    )


def _verdict(
    *,
    tier: int,
    bucket: str | None = None,
    matched: list[str] | None = None,
    core: list[str] | None = None,
    reasons: list[str] | None = None,
) -> dict:
    return {
        "tier": tier,
        "bucket": bucket or ("strong" if tier <= 3 else "possible"),
        "score": 0.5,
        "matched_terms": list(matched or []),
        "core_terms": list(core or []),
        "reasons": list(reasons or []),
    }


# -- state selection -------------------------------------------------------


def test_a_full_core_phrase_needs_no_model_call():
    verdict = _verdict(tier=2, core=["court digitisation"])

    assert ai_state_for(verdict, None) == AI_STATE_NOT_NEEDED


def test_an_unjudged_possible_row_is_pending_not_hidden():
    verdict = _verdict(tier=6)

    state = ai_state_for(verdict, None)
    adjusted = adjust_verdict(verdict, None, {})

    assert state == AI_STATE_PENDING
    assert adjusted["bucket"] == "possible"
    assert adjusted["ai_checked"] is False
    assert any("has not checked" in reason for reason in adjusted["reasons"])


def test_a_current_no_hides_a_possible_row():
    verdict = _verdict(tier=6)

    adjusted = adjust_verdict(verdict, _judgment("no"), {})

    assert adjusted["ai_state"] == AI_STATE_HIDDEN
    assert adjusted["bucket"] == "hidden"
    # The rules rung is kept, so "show hidden" can still explain the row.
    assert adjusted["tier"] == 6
    assert any("different line of work" in reason for reason in adjusted["reasons"])


def test_a_no_against_a_full_core_phrase_parks_instead_of_hiding():
    verdict = _verdict(tier=2, core=["court digitisation"])

    adjusted = adjust_verdict(verdict, _judgment("no"), {})

    assert adjusted["ai_state"] == AI_STATE_PARKED
    assert adjusted["bucket"] == "strong"
    assert adjusted["tier"] == 2
    assert any("human decision" in reason for reason in adjusted["reasons"])


def test_a_no_against_a_single_word_core_term_hides():
    # One word is not a whole phrase; the model may settle a weak match.
    verdict = _verdict(tier=2, core=["digitisation"])

    assert ai_state_for(verdict, _judgment("no")) == AI_STATE_HIDDEN


def test_a_no_against_a_human_relevant_decision_parks():
    # A save is the company's own answer. The model may disagree, but it must
    # not remove a tender a human said is relevant.
    verdict = _verdict(tier=6)

    adjusted = adjust_verdict(
        verdict, _judgment("no"), {}, human_relevant=True
    )

    assert adjusted["ai_state"] == AI_STATE_PARKED
    assert adjusted["bucket"] == "possible"
    assert adjusted["tier"] == 6
    assert any(
        "human decision outranks" in reason for reason in adjusted["reasons"]
    )


def test_a_cached_verdict_recovers_its_core_terms_from_its_own_reasons():
    # A warmed verdict stores reasons, not role lists. It must behave like a
    # freshly computed one, or the same row hides on one request and parks on
    # the next depending on cache warmth.
    cached = _verdict(tier=2, reasons=["Matches your core work: court digitisation"])

    assert ai_state_for(cached, _judgment("no")) == AI_STATE_PARKED


def test_an_unsure_answer_strips_a_strong_badge():
    verdict = _verdict(tier=3, matched=["document scanning"])

    adjusted = adjust_verdict(verdict, _judgment("unsure"), {})

    assert adjusted["ai_state"] == AI_STATE_PENDING
    assert adjusted["tier"] == 4
    assert adjusted["bucket"] == "possible"
    assert any("could not confirm" in reason for reason in adjusted["reasons"])


def test_an_unsure_answer_does_not_demote_a_core_phrase():
    # A tier-1/2 core phrase is ``not_needed`` only when unjudged; a model that
    # looked and could not tell still lowers the claim to possible.
    verdict = _verdict(tier=2, core=["court digitisation"])

    adjusted = adjust_verdict(verdict, _judgment("unsure"), {})

    assert adjusted["ai_state"] == AI_STATE_PENDING
    assert adjusted["tier"] == 4
    assert adjusted["bucket"] == "possible"


def test_an_unanchored_yes_waits_for_confirmation():
    verdict = _verdict(tier=6)
    judgment = _judgment(
        "yes", match_type="exact_core", needs_confirmation=True
    )

    adjusted = adjust_verdict(verdict, judgment, {})

    assert adjusted["ai_state"] == AI_STATE_PENDING
    assert adjusted["tier"] == 6
    assert adjusted["bucket"] == "possible"


def test_a_stale_answer_is_ignored_and_the_row_is_reopened():
    verdict = _verdict(tier=6)
    stale = _judgment("no", prompt_version="2026-11-20.1")

    assert ai_state_for(verdict, stale) == AI_STATE_PENDING
    adjusted = adjust_verdict(verdict, stale, {})
    assert adjusted["bucket"] == "possible"


# -- the kept promotion ----------------------------------------------------


def test_an_exact_core_yes_is_kept_at_the_top_rung():
    verdict = _verdict(tier=6)

    adjusted = adjust_verdict(
        verdict,
        _judgment("yes", match_type="exact_core", company_evidence="court digitisation"),
        {},
    )

    assert adjusted["ai_state"] == AI_STATE_KEPT
    assert adjusted["tier"] == 1
    assert adjusted["bucket"] == "strong"
    assert adjusted["ai_checked"] is True


def test_an_adjacent_yes_stays_in_the_possible_band():
    verdict = _verdict(tier=6)

    adjusted = adjust_verdict(
        verdict, _judgment("yes", match_type="adjacent"), {}
    )

    assert adjusted["ai_state"] == AI_STATE_KEPT
    assert adjusted["tier"] == 4
    assert adjusted["bucket"] == "possible"


def test_a_support_only_yes_never_becomes_strong():
    verdict = _verdict(tier=6)

    adjusted = adjust_verdict(
        verdict, _judgment("yes", match_type="support_only"), {}
    )

    assert adjusted["tier"] == 6
    assert adjusted["bucket"] == "possible"
