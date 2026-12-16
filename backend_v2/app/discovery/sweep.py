"""The nightly listing sweep: listing pages only, never a notice.

A sweep answers "what is on the portal at all". It drives the paged JSON feed in
``feed.py`` through one HTTP session and stores each page before asking for the
next one. A listing row already carries the work, the reference, the portal
tender id, the organisation chain and the dates, which is everything the corpus
needs and everything the read-time matcher needs to decide relevance later.

Two consequences matter:

* No profile is consulted. The corpus is global and per-company relevance is
  computed when the list is read, so a sweep that filtered by profile would bake
  today's profile into the corpus and quietly lose everything the company did
  not declare yet.
* Progress is per page. The caller receives one page, stores it, and commits
  before the next one is asked for. Cancelling therefore keeps every page that
  was already read and costs at most the page in flight.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone


# --------------------------------------------------------------------------- #
# The paged feed sweep
# --------------------------------------------------------------------------- #

#: Where an unfinished pass stores its resume point. One key, because there is
#: one portal and one sweep: two concurrent passes would fight over the same
#: rows and store the same pages twice.
CHECKPOINT_KEY = "portal_listing_sweep"

#: A checkpoint older than this is not resumed. The feed is sorted by publish
#: date, so the rows at a given offset are different a day later; resuming an
#: old cursor would skip the top of today's list and then call the pass
#: complete. A stale checkpoint is dropped and the pass starts from the top.
RESUME_WINDOW_HOURS = 6


def _spent(handler) -> bool:
    """Whether nothing is left that can answer a captcha.

    A handler reports ``exhausted`` (the reader→human chain) or ``spent`` (a
    lone reader). One that reports neither is treated as spent, so an unknown
    answerer cannot turn a stop into an endless retry.
    """

    if handler is None:
        return True
    for attribute in ("exhausted", "spent"):
        value = getattr(handler, attribute, None)
        if isinstance(value, bool):
            return value
    return True


def _struck_out(handler) -> bool:
    """Whether the handler answered, was refused, and has no answer left.

    A refusal is the only thing that makes a stop a *strike*. A handler with no
    strikes that cannot answer (a reader that is off, no person present) leaves
    the pass short of an answer, which the caller reports as the meter or as the
    wall — never as a refusal that did not happen.
    """

    if handler is None:
        return False
    if int(getattr(handler, "strikes", 0)) <= 0:
        return False
    return _spent(handler)


@dataclass(slots=True)
class FeedSweepResult:
    """What a listing pass did, in the terms a run report uses."""

    #: Pages read and stored, including a page re-read to recover drift.
    pages: int = 0
    rows_seen: int = 0
    stored: int = 0
    updated: int = 0
    #: Rows the corpus already held with the same content. A re-read of an
    #: unchanged page lands here, not in ``updated``.
    seen: int = 0
    rejected: int = 0
    rejections: list[str] = field(default_factory=list)
    duplicates: int = 0
    reread_pages: int = 0
    total: int | None = None
    last_offset: int = 0
    next_offset: int | None = None
    stopped: str = "done"
    resumed_from: int | None = None
    captchas_drawn: int = 0
    captcha_answers: int = 0
    strikes: int = 0
    captcha_note: str | None = None
    notes: list[str] = field(default_factory=list)

    def metrics(self) -> dict[str, Any]:
        """The counters, in the shape the run report and the live progress use.

        One shape for both so a page that is still running reads exactly like a
        finished one: the frontend shows these numbers while the pass works and
        does not have to know which half wrote them.
        """

        return {
            "pages": self.pages,
            "rows_seen": self.rows_seen,
            "stored": self.stored,
            "updated": self.updated,
            "seen": self.seen,
            "rejected": self.rejected,
            "duplicates": self.duplicates,
            "reread_pages": self.reread_pages,
            "total_available": self.total,
            "last_offset": self.last_offset,
            "next_offset": self.next_offset,
            "resumed_from": self.resumed_from,
            "captchas_drawn": self.captchas_drawn,
            "captcha_answers": self.captcha_answers,
            "strikes": self.strikes,
            "stopped": self.stopped,
        }


class FeedSweeper:
    """Read the paged feed into the corpus, one committed page at a time."""

    def __init__(self, settings, *, run_id=None) -> None:
        self.settings = settings
        self.run_id = run_id

    # -- the pass ---------------------------------------------------------- #

    def sweep(
        self,
        *,
        portal=None,
        max_pages: int = 0,
        handler=None,
        on_step=None,
        on_progress=None,
        should_stop=None,
    ) -> FeedSweepResult:
        from app.discovery import feed
        from app.discovery.portal import PortalSession

        result = FeedSweepResult()
        # A page report goes out while the walk is still going, so the common
        # shape needs a word for "not finished yet". The pass overwrites this
        # with the reason it actually stopped on every exit path below.
        result.stopped = "running"
        start = self._resume_point(result)

        opened = portal is None
        session = portal if portal is not None else PortalSession.from_settings(self.settings)
        if handler is None and getattr(self.settings, "captcha_ocr_enabled", False):
            from app.discovery.portal_captcha import PortalAnswerer

            handler = PortalAnswerer(session, self.settings)

        page_size = int(getattr(self.settings, "portal_page_size", feed.PAGE_SIZE))
        allowed_strikes = int(getattr(self.settings, "captcha_max_strikes", 3))

        try:
            while True:
                try:
                    walked = feed.walk(
                        session,
                        on_page=lambda page: self._store(
                            page, result, on_step, on_progress, handler
                        ),
                        start_offset=start,
                        limit=page_size,
                        max_pages=max_pages,
                        should_stop=should_stop,
                        handler=handler,
                    )
                except feed.LimitReached as exc:
                    # The meter, not a failure. Every page already stored stays
                    # stored, and the checkpoint is the offset that was refused,
                    # so the next pass picks it up from there. A handler that
                    # answered and was refused is a different report: the meter
                    # was readable and nobody opened it.
                    result.stopped = "limited"
                    result.next_offset = self._checkpoint_offset()
                    result.notes.append(
                        f"The listing allowance ran out: {exc.message}."
                    )
                    if _struck_out(handler):
                        result.stopped = "strikes"
                        result.notes.append(
                            "The captcha answers had all been refused and there "
                            "was nobody left to ask."
                        )
                    return result
                except feed.CaptchaNeeded as exc:
                    # The session holds no challenge and nothing drew one: the
                    # portal guards its index, and there was no reader and no
                    # person to answer. Every page already stored stays stored.
                    result.stopped = "challenge"
                    result.next_offset = self._checkpoint_offset()
                    result.notes.append(
                        "The portal required a captcha answer and none was "
                        f"available ({exc.message})."
                    )
                    if _struck_out(handler):
                        result.stopped = "strikes"
                        result.notes.append(
                            "The captcha answers had all been refused and there "
                            "was nobody left to ask."
                        )
                    return result
                except feed.AnswerRejected as exc:
                    # A refusal is the portal's verdict on one request. It is a
                    # strike, the image is gone, and the pass re-enters at the
                    # page it was refused on so the next answer is a fresh
                    # guess rather than the same one re-sent.
                    #
                    # A refusal of a *sent* answer is counted by the handler, so
                    # take whichever is higher rather than counting it twice.
                    #
                    # The count is the reader's leash, not the pass's: while a
                    # person can still read a picture, the pass hands over
                    # instead of ending. It stops only when the handler has
                    # nothing left to try, which is what ``exhausted`` says.
                    counted = int(getattr(handler, "strikes", 0)) if handler is not None else 0
                    result.strikes = max(counted, result.strikes + 1)
                    exhausted = (
                        True
                        if handler is None
                        else bool(getattr(handler, "exhausted", True))
                    )
                    if result.strikes >= allowed_strikes and exhausted:
                        result.stopped = "strikes"
                        result.next_offset = self._checkpoint_offset()
                        result.notes.append(
                            f"The portal refused {result.strikes} captcha answers "
                            "and there was nobody left to ask, so the run stopped "
                            "rather than keep guessing."
                        )
                        return result
                    result.notes.append(
                        f"A captcha answer was refused ({result.strikes} of "
                        f"{allowed_strikes})."
                    )
                    start = self._checkpoint_offset()
                    continue
                break
        finally:
            if handler is not None:
                result.captchas_drawn = int(getattr(handler, "drawn", 0))
                result.captcha_answers = int(getattr(handler, "sent", 0))
                # The handler counts the answers it sent; the pass counts the
                # refusals it received. Neither may lower the other.
                result.strikes = max(
                    int(getattr(handler, "strikes", 0)), result.strikes
                )
                result.captcha_note = getattr(handler, "last_note", None)
            if opened:
                session.close()

        result.duplicates += walked.duplicates
        result.reread_pages += walked.reread_pages
        result.total = walked.total
        result.next_offset = walked.next_offset
        result.stopped = walked.stopped
        if walked.next_offset is None:
            self._clear_checkpoint()
        return result

    # -- storage ----------------------------------------------------------- #

    def _store(
        self, page, result: FeedSweepResult, on_step, on_progress=None, handler=None
    ) -> None:
        """Store one page and commit before the next page is read.

        This is the whole cancellation contract: a page that reached here is
        stored, so stopping between pages loses at most the page in flight.
        """

        from app.core.db import SessionLocal
        from app.discovery.service import DiscoveryService

        if on_step is not None:
            on_step()

        with SessionLocal() as session:
            service = DiscoveryService(session, self.settings)
            for notice in page.notices:
                read = service.ingest_notice_detailed(
                    notice,
                    run_id=self.run_id,
                    extracted_from="listing_table",
                )
                if read.tender is None:
                    result.rejected += 1
                    if read.reason and read.reason not in result.rejections:
                        result.rejections.append(read.reason)
                elif read.created:
                    result.stored += 1
                elif read.changed:
                    result.updated += 1
                else:
                    result.seen += 1
            session.commit()

        result.pages += 1
        result.rows_seen += page.rows_seen
        result.last_offset = page.offset
        self._save_checkpoint(page.offset + page.limit)
        self._report(result, on_progress, handler=handler)

    # -- live reporting ---------------------------------------------------- #

    def _report(self, result: FeedSweepResult, on_progress, *, handler) -> None:
        """Hand the counters to the caller after a page, so a pass is visible.

        A sweep is a long HTTP pass with no window to watch, so the only honest
        way to see it work is its own numbers. Failures are swallowed: a
        progress write must never stop the pass that is being reported.
        """

        if on_progress is None:
            return
        try:
            if handler is not None:
                result.captchas_drawn = int(getattr(handler, "drawn", 0))
                result.captcha_answers = int(getattr(handler, "sent", 0))
                result.strikes = max(
                    int(getattr(handler, "strikes", 0)), result.strikes
                )
                result.captcha_note = getattr(handler, "last_note", None)
            on_progress(result.metrics())
        except Exception:  # noqa: BLE001 - reporting is never fatal
            pass

    # -- the checkpoint ---------------------------------------------------- #

    def _resume_point(self, result: FeedSweepResult) -> int:
        """The offset to start at: a fresh checkpoint, or the top of the list."""

        from datetime import timedelta

        from app.core.db import SessionLocal
        from app.core.time import utcnow
        from app.repositories.work import AppStateRepository

        with SessionLocal() as session:
            stored = AppStateRepository(session).get(CHECKPOINT_KEY) or {}
        offset = stored.get("offset")
        at = stored.get("at")
        if not isinstance(offset, int) or offset <= 0 or not at:
            return 0
        try:
            when = datetime.fromisoformat(str(at))
        except ValueError:
            return 0
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if utcnow() - when > timedelta(hours=RESUME_WINDOW_HOURS):
            result.notes.append(
                "The previous pass was too old to resume, so this one started "
                "from the top of the list."
            )
            return 0
        result.resumed_from = offset
        result.notes.append(f"Resumed the previous pass at offset {offset}.")
        return offset

    def _save_checkpoint(self, offset: int) -> None:
        from app.core.db import SessionLocal
        from app.core.time import utcnow
        from app.repositories.work import AppStateRepository

        with SessionLocal() as session:
            AppStateRepository(session).set(
                CHECKPOINT_KEY,
                {
                    "offset": int(offset),
                    "at": utcnow().isoformat(),
                    "run_id": str(self.run_id) if self.run_id else None,
                },
            )
            session.commit()

    def _clear_checkpoint(self) -> None:
        from app.core.db import SessionLocal
        from app.models.work import AppState

        with SessionLocal() as session:
            row = session.get(AppState, CHECKPOINT_KEY)
            if row is not None:
                session.delete(row)
                session.commit()

    def _checkpoint_offset(self) -> int:
        from app.core.db import SessionLocal
        from app.repositories.work import AppStateRepository

        with SessionLocal() as session:
            stored = AppStateRepository(session).get(CHECKPOINT_KEY) or {}
        offset = stored.get("offset")
        return offset if isinstance(offset, int) else 0
