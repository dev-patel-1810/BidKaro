"""The counting rules of the fit ladder.

The ladder counts *brief terms*, not words in a notice. These tests pin the
properties the redesign was asked for, because each of them was a real defect:

* a single shared word must not outrank several real phrase matches;
* one phrase must never outrank two phrases;
* a term repeated in the title is still one term;
* two spellings of one phrase are one term;
* a process verb with no object (``processing``) can find a notice, never rank
  it, so an electrical "conversion" notice is not a scanning firm's work;
* support terms never sit on a work rung;
* the region orders rows, it does not promote them.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core.errors import BadRequest
from app.discovery.relevance import classify
from app.discovery.roles import classify_term, is_bare_process_word
from app.discovery.work_text import canonical_term, term_match
from app.services.company_brief import CompanyBriefService


def _company(**kwargs):
    base = {
        "sectors": [],
        "services": [],
        "keywords": [],
        "understanding": [],
        "region": "Maharashtra",
        "profile": {},
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


def _tender(title, *, location="Maharashtra"):
    return SimpleNamespace(
        work_title=title,
        work_type=None,
        authority=None,
        organisation_chain=None,
        location=location,
        region=location,
        reference=None,
        source_type="official_portal",
    )


def _brief(*, core=(), adjacent=(), support=(), generic=()):
    return {
        "core": list(core),
        "adjacent": list(adjacent),
        "support": list(support),
        "generic": list(generic),
    }


def _tier(core=(), adjacent=(), support=(), generic=(), *, title, region="Maharashtra"):
    verdict = classify(
        _company(region=region),
        _tender(title),
        brief_terms=_brief(
            core=core, adjacent=adjacent, support=support, generic=generic
        ),
    )
    return verdict


# -- count rules -----------------------------------------------------------


def test_two_core_phrases_outrank_one_core_phrase():
    """The complaint that started this: 2 phrases must beat 1 phrase."""

    one = _tier(core=["document scanning"], title="Document scanning of files")
    two = _tier(
        core=["document scanning", "examination processing"],
        title="Document scanning and examination processing",
    )

    assert one["tier"] == 2
    assert two["tier"] == 1
    assert two["score"] > one["score"]


def test_two_adjacent_phrases_outrank_one_shared_core_word():
    """A single shared word must never beat two real phrase matches.

    ``processing`` is the word an electrical notice, a fuel notice and a
    scanning notice all use. As a bare core term it used to match all of them
    at rung 2, above two phrases the company actually declared.
    """

    shared_word = _tier(
        core=["processing"],
        title="Processing of an electrical substation drawing",
    )
    two_phrases = _tier(
        adjacent=["document scanning", "examination processing"],
        title="Document scanning and examination processing",
    )

    assert shared_word["tier"] == 6
    assert two_phrases["tier"] == 2
    assert two_phrases["score"] > shared_word["score"]


def test_a_repeated_phrase_is_counted_once():
    once = _tier(
        core=["document scanning"],
        title="Document scanning of examination records",
    )
    repeated = _tier(
        core=["document scanning"],
        title="Document scanning and scanning of records, scanning work",
    )

    assert once["tier"] == repeated["tier"] == 2
    assert once["score"] == repeated["score"]


def test_two_spellings_of_one_phrase_are_one_term():
    """A brief can hold both spellings; the notice is still one match."""

    verdict = _tier(
        core=["document digitisation", "document digitization"],
        title="Document digitization of the archive",
    )

    assert verdict["tier"] == 2
    assert len(verdict["matched_terms"]) == 1


def test_a_shared_word_between_two_terms_is_counted_once():
    """``examination`` must not be two pieces of evidence at once.

    ``examination processing`` (core) and ``examination`` (adjacent) both
    contain the word the notice says. The phrase match claims the word, so the
    adjacent term is not a second, independent term.
    """

    verdict = _tier(
        core=["examination processing"],
        adjacent=["examination"],
        title="Examination processing for the board",
    )

    assert verdict["tier"] == 2


# -- phrase vs shared word -------------------------------------------------


def test_a_single_shared_word_is_not_a_core_match():
    """A multi-word core term matches fully or not at all."""

    assert term_match("processing of examination data", "examination processing") == (
        "full",
        None,
    )
    # Only the process word is shared, so there is no core match.
    result = term_match("conversion of an electric line", "examination processing")
    assert result is None


def test_an_object_overlap_is_the_lowest_visible_rung():
    verdict = _tier(
        core=["metadata conversion"],
        title="Metadata cleanup for a library",
    )

    assert verdict["tier"] == 6
    assert verdict["bucket"] == "possible"
    assert any("object" in reason for reason in verdict["reasons"])


def test_an_object_overlap_lifts_one_adjacent_phrase_to_tier_three():
    verdict = _tier(
        core=["metadata conversion"],
        adjacent=["library services"],
        title="Metadata and library services for the archive",
    )

    assert verdict["tier"] == 3


def test_a_process_word_is_not_an_object_overlap():
    """``conversion`` is shared by every conversion; ``metadata`` is not."""

    verdict = _tier(
        core=["metadata conversion"],
        title="Conversion of an electrical substation",
    )

    assert verdict["tier"] == 7


# -- process words ---------------------------------------------------------


@pytest.mark.parametrize(
    "term",
    ["processing", "handling", "conversion", "scanning", "digitisation", "support"],
)
def test_a_bare_process_word_cannot_be_core_work(term):
    assert is_bare_process_word(term) is True
    assert classify_term(term, confirmed=True) == "generic"


def test_a_process_word_with_an_object_is_still_work():
    assert is_bare_process_word("data conversion") is False
    assert classify_term("data conversion", confirmed=True) == "core"


def test_a_process_word_in_a_brief_is_recall_only():
    """The stored brief v4 holds a bare ``processing`` core term."""

    verdict = _tier(
        core=["processing"],
        title="Processing of examination answer sheets",
    )

    assert verdict["tier"] == 6
    assert any("Generic recall" in reason for reason in verdict["reasons"])


def test_a_phrase_with_the_process_word_still_matches():
    verdict = _tier(
        core=["examination processing"],
        title="Processing of examination answer sheets",
    )

    assert verdict["tier"] == 2


# -- support and generic ---------------------------------------------------


def test_two_support_terms_outrank_one():
    one = _tier(support=["technical support"], title="Technical support for the portal")
    two = _tier(
        support=["technical support", "version control"],
        title="Technical support and version control for the portal",
    )

    assert one["tier"] == 6
    assert two["tier"] == 5
    assert "strong" not in {one["bucket"], two["bucket"]}


def test_support_never_outranks_a_declared_work_phrase():
    support_only = _tier(
        support=["technical support", "version control"],
        title="Technical support and version control for the portal",
    )
    declared = _tier(
        adjacent=["document scanning"],
        title="Document scanning of files",
    )

    assert declared["tier"] < support_only["tier"]


def test_a_generic_word_never_ranks_above_the_bottom_rung():
    verdict = _tier(generic=["technology"], title="Technology upgrade for an office")

    assert verdict["tier"] == 6
    assert verdict["bucket"] == "possible"


# -- the brief editor refuses the same thing -------------------------------


def test_the_brief_editor_refuses_a_process_word_without_an_object():
    from app.core.db import SessionLocal

    with SessionLocal() as session:
        service = CompanyBriefService(session)
        with pytest.raises(BadRequest) as caught:
            service._clean_payload({"core_terms": ["processing"]})

    message = str(caught.value)
    assert "process" in message
    assert "object" in message
    assert "data processing" in message


def test_canonical_term_folds_spelling_and_word_order():
    assert canonical_term("document digitisation") == canonical_term(
        "digitization of the document"
    )
    assert canonical_term("data processing") == canonical_term("processing of data")
