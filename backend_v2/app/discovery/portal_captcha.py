"""Answering the listing captcha on the JSON path.

There is no box to type into here: the answer travels in the listing payload,
so "fill" and "submit" are the same act. That makes the developer path simpler
than the browser one and the rules sharper:

* Nothing happens unless ``CAPTCHA_OCR_ENABLED`` is on.
* The read is sent only when ``captcha_autosubmit_allowed`` is true — enabled,
  autofill, autosubmit *and* a non-production build. A read that is not exactly
  six characters is never sent, because it is not an answer.
* Every refusal is a strike. The run stops at ``captcha_max_strikes``; a wrong
  answer destroys the image, so a strike costs a fresh picture, not a free
  retry. The accounting lives here because this object is the only part of the
  sweep that knows what the portal was told.
* An accepted answer is a confirmed label, and the only kind that is learned.
  A rejected one teaches nothing: it would teach the reader its own mistake.

Nothing about an answer is logged, stored or returned to a caller. The image is
kept only until the portal's verdict arrives, because that pairing is what the
bank learns from, and it is dropped immediately afterwards.

The reader is optional: without ddddocr installed the module still runs, the
sweep simply reports that it could not answer, and a human does.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.discovery import captcha_ocr, portal_mail
from app.discovery.portal import PortalSession, PortalUnavailable

#: A person's answer after the reader strikes out is worth a few tries. A
#: person misreads a picture too, and a typo must not end a pass that has
#: already read forty pages; but a run that is asked again and again is a
#: picture nobody can read, so the pass stops instead of asking forever.
HUMAN_STRIKES = 3


def _describe(read: captcha_ocr.CaptchaRead) -> str:
    """How a read was decided, without repeating the characters it decided."""

    counts: dict[str, int] = {}
    for char in read.chars:
        counts[char.case_source] = counts.get(char.case_source, 0) + 1
    decided = ", ".join(f"{key} {value}" for key, value in sorted(counts.items()))
    return f"sent a {len(read.text)}-character read ({decided or 'no cases'})"


class PortalAnswerer:
    """One session's captcha answerer, with the strike count and the bank."""

    def __init__(
        self,
        session: PortalSession,
        settings: Any,
        *,
        reader: captcha_ocr.CaptchaReader | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self._reader = reader
        #: Pictures drawn, answers sent, refusals received.
        self.drawn = 0
        self.sent = 0
        self.strikes = 0
        self.learned = 0
        #: Why the last read could not be sent, for the run report. The answer
        #: itself is never kept here.
        self.last_note: str | None = None
        self._pending: tuple[bytes, str] | None = None

    # -- the reader -------------------------------------------------------- #

    @property
    def reader(self) -> captcha_ocr.CaptchaReader:
        if self._reader is None:
            self._reader = captcha_ocr.CaptchaReader(
                bank=captcha_ocr.GlyphBank(self.settings.captcha_ocr_bank_path)
            )
        return self._reader

    # -- the handler contract --------------------------------------------- #

    def answer(self, offset: int) -> str | None:
        if not self.settings.captcha_ocr_enabled:
            self.last_note = "the captcha reader is off"
            return None

        if self.spent:
            # Do not burn another picture: the chain hands the next one to a
            # person, who can actually read it.
            self.last_note = (
                f"the reader was refused {self.strikes} time(s), so a person "
                "answers the next picture"
            )
            return None

        try:
            image = self.session.captcha()
        except PortalUnavailable as exc:
            self.last_note = str(exc)
            return None

        self.drawn += 1
        try:
            read = self.reader.read(image)
        except captcha_ocr.CaptchaUnavailable as exc:
            self.last_note = f"the captcha could not be read: {exc}"
            return None

        if not self.settings.captcha_autosubmit_allowed:
            # Read but not sent: this is the measurement path, and it is the
            # one that stays available in a deployment that must not guess.
            self.last_note = (
                f"read {len(read.text)} of 6 characters but auto-submit is off"
            )
            return None

        if not read.length_ok:
            self.last_note = "the read was not six characters"
            return None

        self._pending = (image, read.text)
        self.sent += 1
        # The note describes the read without repeating it: an answer is
        # one-time, and a run report is not the place to echo a credential.
        self.last_note = _describe(read)
        return read.text

    def accepted(self) -> None:
        """The portal took the answer: this picture and text are a label."""

        pending, self._pending = self._pending, None
        if pending is None:
            return
        image, text = pending
        try:
            self.learned += self.reader.learn(image, text)
        except Exception:  # noqa: BLE001 - learning must never fail a sweep
            pass

    def rejected(self) -> None:
        """The portal refused the answer. A strike, and nothing is learned."""

        self._pending = None
        self.strikes += 1
        self.last_note = "the portal refused the answer"

    @property
    def spent(self) -> bool:
        """Whether the reader has used up its strikes and must hand over."""

        return self.strikes >= int(self.settings.captcha_max_strikes)

    # -- reporting --------------------------------------------------------- #

    def summary(self) -> dict[str, Any]:
        return {
            "drawn": self.drawn,
            "sent": self.sent,
            "strikes": self.strikes,
            "learned": self.learned,
            "note": self.last_note,
        }


class HumanAnswerer:
    """The same contract, answered by a person through the app.

    The picture is drawn and shown in the app; the sweep parks with the picture
    attached, a person types the characters, and the next attempt sends them.
    Two rules make that safe:

    * the session that drew the picture is kept in ``portal_mail``, because the
      answer belongs to it — a new session would have a new challenge;
    * an answer is used once and then dropped, and it is never logged, stored or
      echoed back. A refusal costs a fresh picture, so the sweep parks again
      rather than replaying the same characters.

    Parking has to unwind the run (the job model says so), which is why
    ``answer`` raises rather than blocks: the answer is waiting in the mailbox
    when the next attempt asks for it.
    """

    def __init__(
        self,
        session: PortalSession,
        settings: Any,
        *,
        job_id: uuid.UUID,
        park,
    ) -> None:
        self.session = session
        self.settings = settings
        self.job_id = job_id
        self._park = park
        self.drawn = 0
        self.sent = 0
        self.strikes = 0
        self.last_note: str | None = None
        self.parked = 0

    def pending(self) -> bool:
        """Whether a person has already answered and the sweep has not sent it."""

        return portal_mail.has_answer(self.job_id)

    def answer(self, offset: int) -> str | None:
        held = portal_mail.take_answer(self.job_id)
        if held:
            self.sent += 1
            self.last_note = "sent the answer a person typed"
            return held

        try:
            image = self.session.captcha()
        except PortalUnavailable as exc:
            self.last_note = str(exc)
            return None

        self.drawn += 1
        self.parked += 1
        self.last_note = "waiting for a person to answer the picture"
        # Saves the picture, records the challenge and raises JobParked; the
        # session stays held for the answer.
        self._park(image, offset)
        return None

    def accepted(self) -> None:
        self.last_note = "the portal accepted the answer"

    def rejected(self) -> None:
        self.strikes += 1
        self.last_note = "the portal refused the answer a person typed"

    @property
    def spent(self) -> bool:
        """Whether a person has used up their tries at this wall."""

        return self.strikes >= HUMAN_STRIKES

    def summary(self) -> dict[str, Any]:
        return {
            "drawn": self.drawn,
            "sent": self.sent,
            "strikes": self.strikes,
            "parked": self.parked,
            "note": self.last_note,
        }


class ChainedAnswerer:
    """The reader first, then a person — and a person's answer before both.

    The order is deliberate. A pending human answer belongs to the picture the
    portal is currently showing; sending a fresh OCR guess instead would destroy
    that picture and waste the answer the person just typed. So the chain asks
    the human half first when it already holds an answer, and otherwise lets the
    reader try until it runs out of strikes.

    Running out is a hand-over, not the end: the reader stops drawing, the next
    picture is shown to the person, and their answer is the one that is sent.
    A verdict is credited to the half that gave the answer, never to both,
    because counting a reader's strike against the person would deny them the
    single try this chain exists to give.
    """

    def __init__(
        self,
        reader: PortalAnswerer | None = None,
        human: HumanAnswerer | None = None,
    ) -> None:
        self.reader = reader
        self.human = human
        #: Which half answered the request now in flight.
        self._last: str | None = None

    def answer(self, offset: int) -> str | None:
        if self.human is not None and self.human.pending():
            return self._from_human(offset)
        if self.reader is not None and not self.reader.spent:
            text = self.reader.answer(offset)
            if text:
                self._last = "reader"
                return text
            self._last = None
        if self.human is not None and not self.human.spent:
            return self._from_human(offset)
        return None

    def _from_human(self, offset: int) -> str | None:
        self._last = "human"
        return self.human.answer(offset) if self.human is not None else None

    def accepted(self) -> None:
        part = self._answered()
        if part is not None:
            part.accepted()
        self._last = None

    def rejected(self) -> None:
        part = self._answered()
        if part is not None:
            part.rejected()
        self._last = None

    def _answered(self):
        if self._last == "reader":
            return self.reader
        if self._last == "human":
            return self.human
        return None

    @property
    def exhausted(self) -> bool:
        """Whether neither half will answer again, so the pass should stop."""

        reader_done = self.reader is None or self.reader.spent
        human_done = self.human is None or self.human.spent
        return reader_done and human_done

    # -- the reporting surface the sweeper reads -------------------------- #

    @property
    def drawn(self) -> int:
        return sum(int(getattr(part, "drawn", 0)) for part in (self.reader, self.human))

    @property
    def sent(self) -> int:
        return sum(int(getattr(part, "sent", 0)) for part in (self.reader, self.human))

    @property
    def strikes(self) -> int:
        """Every wrong answer counts, whether a reader or a person gave it.

        The stop rule is the same one the question was asked with: three wrong
        answers and the run stops rather than keep guessing.
        """

        return sum(
            int(getattr(part, "strikes", 0)) for part in (self.reader, self.human)
        )

    @property
    def last_note(self) -> str | None:
        """What the half that acted last has to say.

        A chain that always reported the reader's note would tell a person
        "the reader is out of tries" while the app is waiting for them to type,
        which reads as a dead end rather than as a request.
        """

        if self._last == "human" and self.human is not None:
            return self.human.last_note or self._note_of(self.reader)
        if self._last == "reader" and self.reader is not None:
            return self.reader.last_note or self._note_of(self.human)
        if self.human is not None and getattr(self.human, "drawn", 0):
            return self.human.last_note or self._note_of(self.reader)
        return self._note_of(self.reader) or self._note_of(self.human)

    @staticmethod
    def _note_of(part) -> str | None:
        return getattr(part, "last_note", None) if part is not None else None

    def summary(self) -> dict[str, Any]:
        return {
            "reader": self.reader.summary() if self.reader is not None else None,
            "human": self.human.summary() if self.human is not None else None,
            "strikes": self.strikes,
        }
