"""Answering the listing captcha: what is read, what is sent, what is learned.

The rules these tests pin are the operating ones agreed for development work:

* nothing is read unless the reader is switched on;
* nothing is sent unless auto-submit is allowed (and it never is in
  production);
* a refusal is a strike, and a strike teaches nothing;
* an accepted answer is a confirmed label and is the only thing the bank
  learns from.

No real captcha, no real bank and no network are involved: the image is three
bytes of PNG signature and the reader is a stub, because what is under test is
the policy, not the OCR.
"""

from __future__ import annotations

import pytest

from app.core.settings import Settings
from app.discovery import captcha_ocr
from app.discovery.portal import PortalUnavailable
from app.discovery.portal_captcha import ChainedAnswerer, PortalAnswerer

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


class FakeReader:
    def __init__(self, text: str = "Bek7uf", *, length_ok: bool = True) -> None:
        self.text = text
        self.length_ok = length_ok
        self.learned: list[tuple[bytes, str]] = []

    def read(self, image: bytes) -> captcha_ocr.CaptchaRead:
        return captcha_ocr.CaptchaRead(
            text=self.text,
            engine_text=self.text,
            length_ok=self.length_ok,
            chars=[],
            glyphs=[],
        )

    def learn(self, image: bytes, confirmed: str) -> int:
        self.learned.append((image, confirmed))
        return 1


class FakeSession:
    def __init__(self, *, fails: bool = False) -> None:
        self.fails = fails
        self.draws = 0

    def captcha(self, *, stamp: int | None = None) -> bytes:
        self.draws += 1
        if self.fails:
            raise PortalUnavailable("the portal refused the captcha image (401)")
        return PNG


def _settings(**overrides) -> Settings:
    base = {
        "captcha_ocr_enabled": True,
        "captcha_ocr_autofill": True,
        "captcha_ocr_autosubmit": True,
        "app_env": "development",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


def _answerer(settings: Settings, reader: FakeReader, session: FakeSession) -> PortalAnswerer:
    return PortalAnswerer(session, settings, reader=reader)


def test_a_disabled_reader_answers_nothing_and_draws_nothing():
    session = FakeSession()
    answerer = _answerer(_settings(captcha_ocr_enabled=False), FakeReader(), session)
    assert answerer.answer(0) is None
    assert session.draws == 0
    assert answerer.summary()["drawn"] == 0


def test_with_auto_submit_off_the_picture_is_read_but_never_sent():
    """The measurement path: honest about what it would have said."""

    session = FakeSession()
    answerer = _answerer(
        _settings(captcha_ocr_autosubmit=False), FakeReader("Bek7uf"), session
    )
    assert answerer.answer(0) is None
    assert session.draws == 1
    assert answerer.drawn == 1
    assert answerer.sent == 0
    assert "auto-submit is off" in (answerer.last_note or "")


def test_production_is_never_allowed_to_send_an_answer():
    session = FakeSession()
    settings = _settings(app_env="production")
    assert settings.captcha_autosubmit_allowed is False
    answerer = _answerer(settings, FakeReader(), session)
    assert answerer.answer(0) is None
    assert answerer.sent == 0


def test_a_development_answer_is_sent_as_read():
    session = FakeSession()
    answerer = _answerer(_settings(), FakeReader("Bek7uf"), session)
    assert answerer.answer(0) == "Bek7uf"
    assert answerer.sent == 1
    assert session.draws == 1


def test_a_read_that_is_not_six_characters_is_never_sent():
    session = FakeSession()
    answerer = _answerer(
        _settings(), FakeReader("Bek7u", length_ok=False), session
    )
    assert answerer.answer(0) is None
    assert answerer.sent == 0
    assert "not six characters" in (answerer.last_note or "")


def test_the_note_describes_the_read_without_repeating_it():
    reader = FakeReader("Bek7uf")
    answerer = _answerer(_settings(), reader, FakeSession())
    answerer.answer(0)
    assert "Bek7uf" not in (answerer.last_note or "")
    assert "6-character" in (answerer.last_note or "")


def test_an_accepted_answer_is_learned_from_the_picture_it_answered():
    reader = FakeReader("Bek7uf")
    answerer = _answerer(_settings(), reader, FakeSession())
    assert answerer.answer(0) == "Bek7uf"

    answerer.accepted()

    assert reader.learned == [(PNG, "Bek7uf")]
    assert answerer.learned == 1
    # The pairing is dropped as soon as it has been used.
    answerer.accepted()
    assert len(reader.learned) == 1


def test_a_refusal_is_a_strike_and_teaches_nothing():
    reader = FakeReader("Bek7uf")
    answerer = _answerer(_settings(), reader, FakeSession())
    answerer.answer(0)

    answerer.rejected()

    assert answerer.strikes == 1
    assert reader.learned == []
    # A refusal is not learned even if the verdict arrives twice.
    answerer.accepted()
    assert reader.learned == []


def test_a_captcha_that_cannot_be_drawn_is_reported_not_guessed():
    answerer = _answerer(_settings(), FakeReader(), FakeSession(fails=True))
    assert answerer.answer(0) is None
    assert answerer.sent == 0
    assert "401" in (answerer.last_note or "")
    assert answerer.summary()["drawn"] == 0


def test_the_summary_never_carries_the_answer_itself():
    """A one-time credential is not something a report should repeat."""

    answerer = _answerer(_settings(), FakeReader("SeCrEt"), FakeSession())
    assert answerer.answer(0) == "SeCrEt"
    summary = answerer.summary()
    assert "SeCrEt" not in str(summary)
    assert summary["sent"] == 1


# -- handing over to a person ---------------------------------------------- #


def test_a_spent_reader_stops_drawing_and_hands_the_next_picture_over():
    """Three wrong answers, then a person: the picture is not wasted again."""

    session = FakeSession()
    answerer = _answerer(
        _settings(captcha_max_strikes=2), FakeReader(), session
    )
    for _ in range(2):
        assert answerer.answer(0) == "Bek7uf"
        answerer.rejected()

    drawn = session.draws
    assert answerer.spent is True
    assert answerer.answer(0) is None
    assert session.draws == drawn  # no third guess: a person reads the next one
    assert "person" in (answerer.last_note or "")


class StubHalf:
    """A reader or a person, reduced to what the chain asks of it."""

    def __init__(self, answer: str | None) -> None:
        self.answer_text = answer
        self.asked: list[int] = []
        self.accepted_count = 0
        self.rejected_count = 0
        self.strikes = 0
        self.spent = False
        self.pending_flag = False
        self.drawn = 0
        self.last_note: str | None = None

    def pending(self) -> bool:
        return self.pending_flag

    def answer(self, offset: int) -> str | None:
        self.asked.append(offset)
        return self.answer_text

    def accepted(self) -> None:
        self.accepted_count += 1

    def rejected(self) -> None:
        self.strikes += 1
        self.rejected_count += 1


def test_the_chain_hands_over_to_a_person_when_the_reader_is_spent():
    reader = StubHalf("Ab3dE9")
    reader.spent = True
    human = StubHalf("Hx7kq2")
    chain = ChainedAnswerer(reader, human)

    assert chain.answer(0) == "Hx7kq2"
    assert reader.asked == []  # the picture belongs to the person who will read it
    assert human.asked == [0]


def test_a_pending_human_answer_is_used_before_a_fresh_guess():
    """A guess would destroy the picture the person has already read."""

    reader = StubHalf("Ab3dE9")
    human = StubHalf("Hx7kq2")
    human.pending_flag = True
    chain = ChainedAnswerer(reader, human)

    assert chain.answer(0) == "Hx7kq2"
    assert reader.asked == []


def test_a_refusal_is_credited_to_the_half_that_answered():
    reader = StubHalf("Ab3dE9")
    human = StubHalf("Hx7kq2")
    chain = ChainedAnswerer(reader, human)

    assert chain.answer(0) == "Ab3dE9"
    chain.rejected()
    # A reader's strike must not use up the person's one try.
    assert reader.rejected_count == 1
    assert human.rejected_count == 0
    assert human.spent is False


def test_the_chain_reports_the_half_that_answered_last():
    """The message a waiting person reads must be the request, not a dead end."""

    reader = StubHalf(None)
    reader.spent = True
    reader.last_note = "the reader stopped guessing"
    human = StubHalf(None)
    human.drawn = 1
    human.last_note = "waiting for a person to answer the picture"
    chain = ChainedAnswerer(reader, human)

    assert chain.answer(0) is None
    assert "person" in (chain.last_note or "")


def test_the_chain_is_exhausted_only_when_both_halves_are_done():
    reader = StubHalf("Ab3dE9")
    human = StubHalf("Hx7kq2")
    chain = ChainedAnswerer(reader, human)

    assert chain.exhausted is False
    reader.spent = True
    assert chain.exhausted is False  # a person can still read the picture
    human.spent = True
    assert chain.exhausted is True
    assert chain.answer(0) is None
