"""The portal's paged tender feed — the corpus's only source of new rows.

The portal is a single-page app, but the table it draws is one JSON call:
``POST /nggepnic_home_service/activesearch/active-tender-list`` with an
``offset`` and a ``limit``. Nothing here clicks, scrolls or opens a page, and
no browser is involved; the session module supplies the cookie and this module
asks for rows.

Two facts shape the whole design:

* The server caps a page at **70 rows**. The page's own table asks for 10, which
  is why a person reloading four times runs an allowance out after fifty rows:
  one captcha buys a fixed number of *calls*, not of rows. Asking for 70 makes
  the allowance cover seven times as much corpus.
* The order is publish-date, and the underlying list changes while it is being
  read. A tender published mid-sweep pushes rows *down* (which shows up as a
  duplicate, and is harmless) and a tender dropping out shifts rows *up* (which
  shows up as a skipped row). A duplicate is therefore treated as evidence that
  the window moved, and the previous page is re-read once to recover whatever
  fell through the crack. That is cheap, bounded, and honest: the sweep never
  claims a complete pass it cannot see.

A refusal is the portal's own answer, so it is parsed from the body rather than
guessed from the status: ``flag "3"`` is the allowance running out (answer a
captcha and the same offset succeeds), and ``flag "1"`` is an answer the portal
rejected (a strike). The page renders both as the same sentence, which is why
the body is the thing that is read.

This module never answers a captcha itself. It asks an injected answerer for one
when the allowance runs out, and P3 supplies a human or the reader. That keeps
the refusal policy (one answer, one retry, never a loop) in one place.
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from app.discovery import tender_extraction as extraction
from app.discovery.portal import PortalSession

#: The server's hard cap. A larger limit is answered with ``500 Validation
#: Failed``, so this is a fact, not a tuning knob.
PAGE_SIZE = 70

LIST_PATH = "/nggepnic_home_service/activesearch/active-tender-list"

#: The page sends ``sortingOptionValue: null`` and the server sorts by publish
#: date. Null is kept as the default rather than invented: the only order that
#: has been observed working is the server's own.
DEFAULT_SORT: str | None = None

#: How many previous pages one pass may re-read to recover rows that shifted
#: past the window. A sweep that keeps drifting will not loop: it reports what
#: it did and leaves the rest to the next run.
MAX_REREADS = 3

#: How many times one offset may ask for a fresh captcha after the portal says
#: its session holds none. One is the normal case (the first call of a fresh
#: session); a re-mint can cost one more. The guard stops a portal that answers
#: "no captcha" forever from turning a pass into a draw loop.
MAX_CAPTCHA_REDRAWS = 3


class FeedRefused(RuntimeError):
    """The portal refused a listing call, and said why in the body."""

    def __init__(
        self,
        *,
        status: int,
        flag: str | None,
        message: str,
        body: Any,
        offset: int,
    ) -> None:
        self.status = status
        self.flag = flag
        self.message = message
        self.body = body
        self.offset = offset
        super().__init__(
            f"the portal refused listing offset {offset} "
            f"(status {status}, flag {flag or 'none'}): {message}"
        )


class LimitReached(FeedRefused):
    """``flag "3"``: the listing allowance is spent, a captcha is needed.

    This is the meter, not a failure. The caller answers one captcha and asks
    for the same offset again.
    """


class AnswerRejected(FeedRefused):
    """``flag "1"``: the captcha answer was refused. This is a strike."""


class CaptchaNeeded(FeedRefused):
    """A captcha this session cannot satisfy, so one must be drawn.

    Two bodies mean it: ``flag "5"`` ("captcha not found in server session"),
    and ``flag "1"`` on a call that carried **no** answer while a picture was
    pending. The portal tracks the challenge server-side, so a call made before
    any picture was drawn — or after the session was re-minted, which is what a
    ``401`` does — is refused even though it carried no answer at all. It is
    not a strike: nothing was refused, and the one reaction that works is to
    draw a fresh picture, answer it and ask for the same offset again.
    """


class FeedUnreadable(RuntimeError):
    """The portal answered something that is not the feed we asked for."""


class CaptchaHandler(Protocol):
    """What the walk asks for when an answer is needed.

    ``answer`` returns the text to send, or ``None`` when it cannot answer and
    the refusal should be reported instead of retried. The walk then tells the
    handler what the portal said: ``accepted`` when the same offset finally
    answered, ``rejected`` when it refused the answer. Teaching from an
    accepted answer belongs to the handler, and so does counting strikes; the
    walk only reports the verdict it saw.
    """

    def answer(self, offset: int) -> str | None: ...

    def accepted(self) -> None: ...

    def rejected(self) -> None: ...


def listing_payload(
    offset: int,
    *,
    limit: int = PAGE_SIZE,
    sort: str | None = DEFAULT_SORT,
    captcha: str | None = None,
) -> dict[str, Any]:
    """The exact body the page sends, with the page size under our control.

    ``limit`` is a string in the portal's own payload, and the null fields are
    part of the contract rather than noise: the endpoint is the same call the
    tender table uses, filtered by none of its filters.
    """

    payload: dict[str, Any] = {
        "limit": str(limit),
        "offset": int(offset),
        # The count and the page come back from the same call. Asked with
        # ``false``, the portal answers ``tendersCount: 0`` and no count, and a
        # walk that trusts it reads the first page as the end of the list.
        "isCountRequest": True,
        "tenderId": None,
        "tenderTitle": None,
        "sortingOptionValue": sort,
    }
    if captcha is not None:
        # Single-use: the answer is attached to exactly one call and never
        # carried forward to the next one.
        payload["captcha"] = captcha
    return payload


def _text(value: Any) -> str:
    """Portal text as the page shows it: entities decoded, whitespace collapsed."""

    if value is None:
        return ""
    return html.unescape(extraction.normalize_text(str(value)))


def _is_false(value: Any) -> bool:
    if isinstance(value, bool):
        return value is False
    return str(value or "").strip().casefold() in {"false", "0", "no"}


def _count(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class FeedRow:
    """One row of the tender table, as the feed states it.

    Nothing is derived here that the row does not carry. ``authority`` is the
    first segment of the portal's own organisation chain because that is how
    the table names the buyer; the chain itself is kept whole.
    """

    work_item_id: str | None
    tender_id: str | None
    reference: str | None
    title: str
    chain: str | None
    authority: str | None
    published: str | None
    closing: str | None
    opening: str | None
    value: str | None

    def as_notice(self, *, offset: int, position: int) -> dict[str, Any]:
        """The notice shape the ingestion service already understands.

        ``page_text`` is empty and ``verified`` is false on purpose: a listing
        row is what the portal printed in a table, not the notice page. The
        observation trail records it as such, and nothing here is presented as
        a citation.

        ``work_item_id`` is the opaque token the detail endpoint takes. It is
        carried on the notice but never stored as the tender's identity: the
        durable id is ``tender_id``.
        """

        return {
            "title": self.title[:400],
            "tender_id": self.tender_id,
            "reference_number": self.reference,
            "closing_date": self.closing or "",
            "publishing_date": self.published or "",
            "opening_date": self.opening or "",
            "authority": self.authority,
            "organisation_chain": self.chain,
            "location": None,
            "value": self.value,
            "listing_url": None,
            "notice_url": None,
            "page_text": "",
            "verified": False,
            "work_item_id": self.work_item_id,
            "sweep": {
                "offset": offset,
                "row_position": position,
            },
        }


def parse_row(raw: dict[str, Any]) -> FeedRow | None:
    """One feed object as a row, or ``None`` when it is not a tender.

    A row with no title cannot name a work, so it is counted as blank rather
    than stored as a tender with an empty heading. A row with a title but no
    portal id is still a tender: the ingestion service has a deterministic
    fallback identity for exactly that case.
    """

    if not isinstance(raw, dict):
        return None
    title = _text(raw.get("tenderTitle"))
    if not title:
        return None

    chain = _text(raw.get("orgChain")) or None
    authority = None
    if chain:
        authority = extraction.normalize_text(chain.split("||", 1)[0]) or None

    # ``showTenderValue: false`` means the portal is hiding the value. Storing
    # it anyway would publish a number the notice does not show.
    value = None if _is_false(raw.get("showTenderValue")) else (_text(raw.get("tenderValue")) or None)

    return FeedRow(
        work_item_id=_text(raw.get("id")) or None,
        tender_id=extraction.normalize_tender_id(_text(raw.get("tenderId"))),
        reference=_text(raw.get("tenderRefNo")) or None,
        title=title,
        chain=chain,
        authority=authority,
        published=_text(raw.get("publishDate")) or None,
        closing=_text(raw.get("closingDate")) or None,
        opening=_text(raw.get("openingDate")) or None,
        value=value,
    )


@dataclass(slots=True)
class FeedPage:
    """One page of the feed, already turned into ingestible notices."""

    offset: int
    limit: int
    rows_seen: int
    blank: int
    total: int | None
    notices: list[dict[str, Any]] = field(default_factory=list)
    #: Filled by the walk, not by the parse: a duplicate is only a duplicate
    #: relative to the pages already read in the same pass.
    duplicates: int = 0


def parse_page(payload: Any, *, offset: int, limit: int) -> FeedPage:
    """The listing response as a page of notices.

    The body is untrusted like every other portal answer: a missing list is an
    empty page, a malformed row is skipped, and a body that is not the object
    we asked for is an error rather than an empty result. "No tenders" and
    "not the feed" must never read the same, because one is data and the other
    is a bug.
    """

    if not isinstance(payload, dict) or "tenderDetailListDto" not in payload:
        raise FeedUnreadable(
            "the listing response carried no tenderDetailListDto; "
            f"it was {type(payload).__name__}"
        )
    rows = payload.get("tenderDetailListDto") or []
    if not isinstance(rows, list):
        raise FeedUnreadable("tenderDetailListDto was not a list")

    notices: list[dict[str, Any]] = []
    blank = 0
    for position, raw in enumerate(rows, start=1):
        row = parse_row(raw)
        if row is None:
            blank += 1
            continue
        notices.append(row.as_notice(offset=offset, position=position))

    return FeedPage(
        offset=offset,
        limit=limit,
        rows_seen=len(rows),
        blank=blank,
        # A stated ``0`` is not a count: the portal sends it when the count was
        # not asked for. Reporting it as the total would tell the walk the list
        # is empty while it is holding a full page of rows.
        total=_count(payload.get("tendersCount")) or None,
        notices=notices,
    )


def _refusal(
    response: Any, *, offset: int, answered: bool = True
) -> FeedRefused | None:
    """Read a refusal out of the body, or ``None`` when the call succeeded.

    The status alone cannot separate the refusals: the portal answers ``400``
    for all of them, and the page renders one sentence for all of them. The
    body's ``flag`` is the only honest discriminator, and for ``flag "1"`` the
    request itself says whether an answer was even sent: the portal answers
    "invalid Captcha." both to a wrong answer *and* to a call that carried
    none, and only the first is the reader's mistake.
    """

    if response.status_code < 400:
        return None

    body: Any = None
    try:
        body = response.json()
    except ValueError:
        body = None

    flag = None
    message = ""
    if isinstance(body, dict):
        flag = None if body.get("flag") is None else str(body.get("flag"))
        details = body.get("error-details")
        # A rejected answer names the field inside ``error-details`` ("Invalid
        # CAPTCHA"); that sentence says why, so it outranks the generic
        # "VALIDATION FAILED" headline. Shape C puts its reason in the same key
        # as a bare string, and that one is the message too.
        reason = details.get("captcha") if isinstance(details, dict) else details
        message = str(reason or body.get("error") or "")
    if not message:
        message = response.text[:300] or f"status {response.status_code}"

    common = {
        "status": response.status_code,
        "flag": flag,
        "message": message,
        "body": body,
        "offset": offset,
    }
    if flag == "3" or "limit reached" in message.casefold():
        return LimitReached(**common)
    if flag == "1" and answered:
        return AnswerRejected(**common)
    if flag == "1":
        # "invalid Captcha." on a call that carried none: this session has a
        # picture waiting and nobody validated it. Drawing and answering is the
        # fix, and blaming the reader for it would spend its strikes on a guess
        # it never made.
        return CaptchaNeeded(**common)
    if flag == "5" or "not found in server session" in message.casefold():
        # No challenge is pending for this session: draw one and answer it.
        return CaptchaNeeded(**common)
    return FeedRefused(**common)


def read_page(
    session: PortalSession,
    *,
    offset: int,
    limit: int = PAGE_SIZE,
    sort: str | None = DEFAULT_SORT,
    captcha: str | None = None,
) -> FeedPage:
    """Ask for one page. A refusal is raised, never turned into an empty page."""

    response = session.post(
        LIST_PATH,
        json=listing_payload(offset, limit=limit, sort=sort, captcha=captcha),
    )
    refusal = _refusal(response, offset=offset, answered=captcha is not None)
    if refusal is not None:
        raise refusal
    try:
        payload = response.json()
    except ValueError as exc:
        raise FeedUnreadable(
            f"the listing answered {response.status_code} with a body that is not JSON"
        ) from exc
    return parse_page(payload, offset=offset, limit=limit)


@dataclass(slots=True)
class FeedResult:
    """What a pass actually did, in the terms a run report uses."""

    pages: int = 0
    rows_seen: int = 0
    notices: int = 0
    unique: int = 0
    duplicates: int = 0
    blank: int = 0
    total: int | None = None
    last_offset: int = 0
    #: ``None`` means the pass reached the end; otherwise it is where to resume.
    next_offset: int | None = None
    stopped: str = "done"
    reread_pages: int = 0


PageSink = Callable[[FeedPage], None]


def walk(
    session: PortalSession,
    *,
    on_page: PageSink,
    start_offset: int = 0,
    limit: int = PAGE_SIZE,
    sort: str | None = DEFAULT_SORT,
    max_pages: int = 0,
    should_stop: Callable[[], bool] | None = None,
    handler: CaptchaHandler | None = None,
) -> FeedResult:
    """Read the feed from ``start_offset`` to the end, one page at a time.

    ``on_page`` is called before the next page is asked for, so a caller that
    stores and commits there keeps every page it was given. ``start_offset`` is
    the resume point; nothing here holds a cursor of its own.

    A ``flag "3"`` is answered once per offset and retried once. A second limit
    on the same offset is reported rather than looped on, and the answer is
    never reused: the portal invalidates it on use.

    A ``flag "5"`` is the same request answered "this session has no captcha".
    It happens on the first call of a fresh session — drawing is what puts a
    challenge in the session — and after a ``401`` re-mint. Nothing was
    refused, so the walk draws, answers and asks again, up to
    ``MAX_CAPTCHA_REDRAWS`` times per offset before reporting it.

    The count comes from the same call (``isCountRequest``), and the pass ends
    at the offset it states. A stated ``0`` is not a count and is treated as
    unknown, so a portal that answers none still pages until a short page — or
    until a full page repeats, which is the only honest sign that the window
    has stopped moving.
    """

    result = FeedResult(last_offset=start_offset, next_offset=start_offset)
    seen: dict[str, int] = {}
    reread: set[int] = set()
    offset = start_offset
    #: Answers tried per offset. A limit is answered once; a missing challenge
    #: is answered again after a re-mint, but not forever.
    answered: dict[int, int] = {}

    while True:
        if should_stop is not None and should_stop():
            result.stopped = "cancelled"
            result.next_offset = offset
            return result
        if max_pages and result.pages >= max_pages:
            result.stopped = "capped"
            result.next_offset = offset
            return result

        try:
            page = read_page(session, offset=offset, limit=limit, sort=sort)
        except (LimitReached, CaptchaNeeded) as refusal:
            # ``limit`` is answered once, because a second refusal on the same
            # offset means the answer did not open it. ``needed`` is answered
            # again after a re-mint, because nothing was refused there.
            allowed = (
                MAX_CAPTCHA_REDRAWS
                if isinstance(refusal, CaptchaNeeded)
                else 1
            )
            if handler is None or answered.get(offset, 0) >= allowed:
                raise
            answer = handler.answer(offset)
            if not answer:
                raise
            # An answer is progress, not a retry: the same offset is asked for
            # once, with exactly this answer attached.
            answered[offset] = answered.get(offset, 0) + 1
            try:
                page = read_page(
                    session, offset=offset, limit=limit, sort=sort, captcha=answer
                )
            except AnswerRejected:
                # The portal's verdict, not ours. The handler decides what a
                # refusal means; the walk only makes sure it is told and does
                # not guess again with the same answer.
                handler.rejected()
                raise
            else:
                handler.accepted()

        # Drift: an id already read means the window moved under us, so rows
        # may have slipped past. The previous page is re-read once to recover
        # them; the guard keeps a drifting feed from turning into a loop.
        previous = offset - limit
        named = [
            notice["tender_id"]
            for notice in page.notices
            if notice.get("tender_id")
        ]
        duplicates = sum(1 for tender_id in named if tender_id in seen)
        # Every row on a full page had already been read. Either the list is
        # tiny and the portal is repeating it past the end, or the offset was
        # ignored; either way asking again would return the same page, so this
        # is a place to stop rather than a page to store twice.
        repeated = bool(named) and all(tender_id in seen for tender_id in named)
        page.duplicates = duplicates
        for notice in page.notices:
            tender_id = notice.get("tender_id")
            if tender_id and tender_id not in seen:
                seen[tender_id] = offset

        result.pages += 1
        result.rows_seen += page.rows_seen
        result.notices += len(page.notices)
        result.duplicates += duplicates
        result.blank += page.blank
        result.unique = len(seen)
        if page.total is not None:
            result.total = page.total
        result.last_offset = offset
        on_page(page)

        # A page that repeats every row it was already given is not drift: the
        # window is not moving, so re-reading it would only spend a call to
        # learn the same thing. The end checks below use ``repeated``.
        if (
            duplicates
            and not repeated
            and previous >= start_offset
            and previous not in reread
            and result.reread_pages < MAX_REREADS
        ):
            reread.add(previous)
            result.reread_pages += 1
            earlier = read_page(session, offset=previous, limit=limit, sort=sort)
            result.pages += 1
            result.rows_seen += earlier.rows_seen
            result.notices += len(earlier.notices)
            result.blank += earlier.blank
            on_page(earlier)
            for notice in earlier.notices:
                tender_id = notice.get("tender_id")
                if tender_id and tender_id not in seen:
                    seen[tender_id] = earlier.offset
            result.unique = len(seen)

        # The end is a page that is short of the limit, an empty page, an
        # offset that has reached the count the portal itself reported, or —
        # when the portal stated no count — a full page whose every row was
        # already read, because the window is no longer moving.
        next_offset = offset + limit
        if page.rows_seen < limit:
            result.next_offset = None
            result.stopped = "done"
            return result
        if result.total is not None and next_offset >= result.total:
            result.next_offset = None
            result.stopped = "done"
            return result
        if result.total is None and repeated:
            result.next_offset = None
            result.stopped = "done"
            return result
        offset = next_offset
        result.next_offset = offset
        result.stopped = "running"
