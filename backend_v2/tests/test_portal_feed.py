from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from app.discovery import feed
from app.discovery.feed import (
    AnswerRejected,
    FeedRefused,
    FeedUnreadable,
    LimitReached,
    PAGE_SIZE,
    listing_payload,
    parse_page,
    parse_row,
    walk,
)
from app.discovery.portal import SESSION_COOKIE, PortalSession
from tests.helpers import FakeListingPortal as FakePortal, MINT_PATH as MINT, feed_row as row

BASE = "https://etenders.gov.in"

class Handler:
    """A captcha handler that answers with whatever it was given."""

    def __init__(self, answer: str | None = "Ab3dE9") -> None:
        self._answer = answer
        self.asked: list[int] = []
        self.accepted_count = 0
        self.rejected_count = 0

    def answer(self, offset: int) -> str | None:
        self.asked.append(offset)
        return self._answer

    def accepted(self) -> None:
        self.accepted_count += 1

    def rejected(self) -> None:
        self.rejected_count += 1


# -- payload --------------------------------------------------------------- #


def test_the_payload_is_the_page_s_own_body_with_our_page_size():
    payload = listing_payload(70, limit=PAGE_SIZE)
    assert payload == {
        "limit": "70",
        "offset": 70,
        # The count arrives from the same call; without the flag the portal
        # answers "0" and the first page looks like the whole list.
        "isCountRequest": True,
        "tenderId": None,
        "tenderTitle": None,
        "sortingOptionValue": None,
    }


def test_the_page_size_setting_cannot_exceed_the_server_s_cap():
    from app.core.settings import Settings

    assert Settings().portal_page_size == PAGE_SIZE
    with pytest.raises(Exception):
        Settings(portal_page_size=100, _env_file=None)


def test_no_captcha_key_is_sent_until_there_is_an_answer():
    assert "captcha" not in listing_payload(0)
    assert listing_payload(0, captcha="Ab3dE9")["captcha"] == "Ab3dE9"


# -- parsing --------------------------------------------------------------- #


def test_a_row_becomes_a_notice_with_the_portal_s_own_fields():
    parsed = parse_row(row("2026_NHAI_300338_1", work_item_id="b0ayX1TfB5Upjuo2Thhk6A"))
    assert parsed is not None
    assert parsed.work_item_id == "b0ayX1TfB5Upjuo2Thhk6A"
    assert parsed.tender_id == "2026_NHAI_300338_1"
    assert parsed.reference == "NHAI/ROC/2026/1"
    assert parsed.authority == "NHAI"
    assert parsed.chain.startswith("NHAI||Ministry")
    assert parsed.closing == "31-Dec-2026 06:00 PM"

    notice = parsed.as_notice(offset=70, position=3)
    assert notice["sweep"] == {"offset": 70, "row_position": 3}
    assert notice["page_text"] == ""
    assert notice["verified"] is False
    # A listing row cannot cite a notice address: the portal binds that
    # address to the session that opened it.
    assert notice["notice_url"] is None
    assert notice["listing_url"] is None


def test_a_row_without_a_title_is_not_a_tender():
    assert parse_row(row("2026_X_1", title="   ")) is None
    assert parse_row(row("2026_X_1", title="")) is None


def test_a_hidden_value_is_not_stored_even_when_the_row_carries_one():
    parsed = parse_row(row("2026_X_1", value="99,99,999.00", show_value=False))
    assert parsed is not None
    assert parsed.value is None
    hidden_as_string = parse_row(row("2026_X_1", show_value="false"))
    assert hidden_as_string is not None and hidden_as_string.value is None


def test_a_tender_without_a_portal_id_is_still_read():
    """The ingestion service has a deterministic fallback identity."""

    parsed = parse_row(row("", reference="REF/1"))
    assert parsed is not None
    assert parsed.tender_id is None
    assert parsed.reference == "REF/1"


def test_entities_are_decoded_the_way_the_table_shows_them():
    parsed = parse_row(row("2026_X_1", title="Road &amp; bridge  work"))
    assert parsed is not None
    assert parsed.title == "Road & bridge work"


def test_a_page_carries_the_count_the_portal_reported():
    payload = {"tenderDetailListDto": [row("a"), row("b")], "tendersCount": "2074"}
    page = parse_page(payload, offset=0, limit=70)
    assert page.total == 2074
    assert page.rows_seen == 2
    assert len(page.notices) == 2


def test_a_count_of_zero_is_unknown_not_an_empty_corpus():
    """The portal answers ``0`` when the count was not asked for.

    Reading that as the total is what once made a 3,000-tender portal look
    finished after one page.
    """

    payload = {"tenderDetailListDto": [row("a")], "tendersCount": 0}
    assert parse_page(payload, offset=0, limit=70).total is None
    payload = {"tenderDetailListDto": [row("a")]}
    assert parse_page(payload, offset=0, limit=70).total is None


def test_blank_rows_are_counted_rather_than_stored():
    payload = {"tenderDetailListDto": [row("a"), {"tenderTitle": ""}], "tendersCount": 2}
    page = parse_page(payload, offset=0, limit=70)
    assert page.blank == 1
    assert len(page.notices) == 1


def test_a_body_without_the_list_is_an_error_not_an_empty_page():
    with pytest.raises(FeedUnreadable):
        parse_page({"tendersCount": 0}, offset=0, limit=70)
    with pytest.raises(FeedUnreadable):
        parse_page("nope", offset=0, limit=70)


# -- paging ---------------------------------------------------------------- #


def test_a_pass_reads_pages_until_a_short_one():
    portal = FakePortal([row(f"2026_X_{index}") for index in range(5)])
    pages = []
    with portal.session() as session:
        result = walk(
            session,
            on_page=pages.append,
            limit=2,
        )

    assert [page.offset for page in pages] == [0, 2, 4]
    assert result.stopped == "done"
    assert result.next_offset is None
    assert result.pages == 3
    assert result.unique == 5
    assert result.total == 5


def test_a_pass_stops_at_the_count_when_the_last_page_is_full():
    portal = FakePortal([row(f"2026_X_{index}") for index in range(4)])
    pages = []
    with portal.session() as session:
        result = walk(session, on_page=pages.append, limit=2)

    assert [page.offset for page in pages] == [0, 2]
    assert result.stopped == "done"
    assert len(portal.listing_calls) == 2


def test_a_portal_that_states_no_count_is_paged_to_the_last_short_page():
    """A ``0`` count must not be read as "the list is empty"."""

    portal = FakePortal([row(f"2026_X_{index}") for index in range(5)])
    portal.count = 0
    pages = []

    with portal.session() as session:
        result = walk(session, on_page=pages.append, limit=2)

    assert [page.offset for page in pages] == [0, 2, 4]
    assert result.stopped == "done"
    assert result.total is None
    assert result.unique == 5


def test_a_feed_that_repeats_a_full_page_stops_instead_of_looping():
    """With no count, a page of nothing new is the only sign of the end."""

    rows = [row("2026_X_1"), row("2026_X_2")]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MINT:
            return httpx.Response(
                200, headers={"set-cookie": f"{SESSION_COOKIE}=s; Path=/"}
            )
        # Every offset answers the same two rows and no count, the way a feed
        # that ignored the offset would.
        return httpx.Response(200, json={"tenderDetailListDto": rows})

    session = PortalSession(BASE, MINT, transport=httpx.MockTransport(handler))
    pages = []
    try:
        result = walk(session, on_page=pages.append, limit=2)
    finally:
        session.close()

    assert [page.offset for page in pages] == [0, 2]
    assert result.stopped == "done"
    assert result.unique == 2


def test_a_pass_asks_for_seventy_rows_by_default():
    portal = FakePortal([row(f"2026_X_{index}") for index in range(3)])
    with portal.session() as session:
        walk(session, on_page=lambda page: None)

    assert portal.listing_calls[0]["limit"] == "70"
    assert portal.listing_calls[0]["offset"] == 0


def test_a_cancelled_pass_says_where_to_resume():
    portal = FakePortal([row(f"2026_X_{index}") for index in range(9)])
    pages: list[feed.FeedPage] = []

    def stop() -> bool:
        return len(pages) >= 2

    with portal.session() as session:
        result = walk(session, on_page=pages.append, limit=2, should_stop=stop)

    assert result.stopped == "cancelled"
    assert result.next_offset == 4
    # Two pages were stored and the third was never asked for.
    assert len(portal.listing_calls) == 2


def test_a_pass_can_resume_from_a_checkpoint():
    portal = FakePortal([row(f"2026_X_{index}") for index in range(6)])
    pages: list[feed.FeedPage] = []
    with portal.session() as session:
        result = walk(session, on_page=pages.append, limit=2, start_offset=4)

    assert [page.offset for page in pages] == [4]
    assert result.last_offset == 4
    assert portal.listing_calls[0]["offset"] == 4


def test_a_row_that_moved_past_the_window_is_recovered_by_rereading_the_page():
    """A duplicate proves the window moved; the page before it is re-read once."""

    rows = [row("A"), row("B"), row("B"), row("C"), row("D")]
    portal = FakePortal(rows)
    pages: list[feed.FeedPage] = []

    with portal.session() as session:
        result = walk(session, on_page=pages.append, limit=2)

    assert result.duplicates == 1
    assert result.reread_pages == 1
    # offsets read: 0, 2 (duplicate), re-read 0, 4 (short)
    assert [call["offset"] for call in portal.listing_calls] == [0, 2, 0, 4]
    assert result.unique == 4


def test_rereading_is_bounded_so_a_drifting_feed_does_not_loop():
    """Every page repeats the previous page's last row: still bounded."""

    rows: list[dict[str, Any]] = []
    for index in range(12):
        rows.append(row(f"T{index}"))
        if index and index % 2 == 1:
            rows.append(row(f"T{index}"))  # a duplicate on every second page

    portal = FakePortal(rows)
    with portal.session() as session:
        result = walk(session, on_page=lambda page: None, limit=2)

    assert result.reread_pages <= feed.MAX_REREADS
    assert result.stopped == "done"


# -- refusals -------------------------------------------------------------- #


def test_the_limit_is_read_from_the_body_not_guessed_from_the_status():
    portal = FakePortal([row("A")])
    portal.limit_offsets = {0}
    with portal.session() as session:
        with pytest.raises(LimitReached) as raised:
            walk(session, on_page=lambda page: None)

    assert raised.value.status == 400
    assert raised.value.flag == "3"
    assert raised.value.body["error-details"]["captcha"] == "Limit reached"


def test_an_answer_is_attached_to_one_call_and_the_offset_succeeds():
    portal = FakePortal([row("A", work_item_id="item-A")])
    portal.limit_offsets = {0}
    pages: list[feed.FeedPage] = []
    handler = Handler()

    with portal.session() as session:
        result = walk(
            session,
            on_page=pages.append,
            handler=handler,
        )

    assert result.stopped == "done"
    assert len(pages) == 1
    assert portal.listing_calls[0].get("captcha") is None
    assert portal.listing_calls[1]["captcha"] == "Ab3dE9"
    assert portal.listing_calls[1]["offset"] == 0
    assert handler.asked == [0]
    # The portal took the answer, so the handler is told it was accepted and
    # may learn from it.
    assert handler.accepted_count == 1
    assert handler.rejected_count == 0


def test_an_unanswerable_limit_is_reported_after_one_call():
    portal = FakePortal([row("A")])
    portal.limit_offsets = {0}
    handler = Handler(None)
    with portal.session() as session:
        with pytest.raises(LimitReached):
            walk(session, on_page=lambda page: None, handler=handler)

    assert len(portal.listing_calls) == 1
    assert handler.accepted_count == 0


def test_a_session_with_no_captcha_is_answered_and_the_pass_continues():
    """The real first call: the portal refuses because nothing was drawn yet."""

    portal = FakePortal([row("A", work_item_id="item-A")], needs_answer_first=True)
    pages: list[feed.FeedPage] = []
    handler = Handler()

    with portal.session() as session:
        result = walk(session, on_page=pages.append, handler=handler)

    assert result.stopped == "done"
    assert len(pages) == 1
    # The refusal is not a strike: nothing was answered and refused.
    assert handler.rejected_count == 0
    assert handler.accepted_count == 1
    assert handler.asked == [0]
    assert portal.listing_calls[0].get("captcha") is None
    assert portal.listing_calls[1]["captcha"] == "Ab3dE9"


def test_a_session_with_no_captcha_and_no_answerer_is_reported():
    portal = FakePortal([row("A")], needs_answer_first=True)
    with portal.session() as session:
        with pytest.raises(feed.CaptchaNeeded):
            walk(session, on_page=lambda page: None)

    # One call, and the refusal names what is missing rather than counting a
    # strike for an answer nobody sent.
    assert len(portal.listing_calls) == 1


def test_a_rejected_answer_is_a_strike_and_is_not_retried():
    portal = FakePortal([row("A")])
    portal.limit_offsets = {0}
    portal.rejected_offsets = {0}
    handler = Handler("wrong!")
    with portal.session() as session:
        with pytest.raises(AnswerRejected):
            walk(session, on_page=lambda page: None, handler=handler)

    # One refusal, one answered attempt, no second guess.
    assert [call["offset"] for call in portal.listing_calls] == [0, 0]
    assert portal.listing_calls[-1]["captcha"] == "wrong!"
    assert handler.rejected_count == 1
    assert handler.accepted_count == 0


def _answer_refusal():
    """The portal's answer to a listing call whose captcha it did not accept.

    The live portal replies with this shape to *two* different situations: an
    answer that was wrong, and a call that carried no answer at all while a
    picture was pending in the session. Only the first is a strike.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MINT:
            return httpx.Response(
                200, headers={"set-cookie": f"{SESSION_COOKIE}=s; Path=/"}
            )
        return httpx.Response(
            400,
            json={
                "status-code": 400,
                "flag": "1",
                "error": "VALIDATION FAILED",
                "error-details": {"captcha": "invalid Captcha."},
            },
        )

    return handler


def test_a_refusal_of_a_captcha_we_never_sent_is_not_a_strike():
    session = PortalSession(BASE, MINT, transport=httpx.MockTransport(_answer_refusal()))
    with pytest.raises(feed.CaptchaNeeded) as raised:
        feed.read_page(session, offset=0)

    assert not isinstance(raised.value, feed.AnswerRejected)
    assert raised.value.message == "invalid Captcha."


def test_a_refusal_of_a_sent_answer_is_a_strike():
    session = PortalSession(BASE, MINT, transport=httpx.MockTransport(_answer_refusal()))
    with pytest.raises(feed.AnswerRejected) as raised:
        feed.read_page(session, offset=0, captcha="Ab3dE9")

    assert raised.value.flag == "1"
    assert raised.value.message == "invalid Captcha."


def test_any_other_refusal_is_returned_with_its_message():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MINT:
            return httpx.Response(
                200, headers={"set-cookie": f"{SESSION_COOKIE}=s; Path=/"}
            )
        return httpx.Response(
            400,
            json={"status-code": 400, "flag": "6", "error": "request not valid"},
        )

    session = PortalSession(BASE, MINT, transport=httpx.MockTransport(handler))
    with pytest.raises(FeedRefused) as raised:
        feed.read_page(session, offset=0)
    assert raised.value.flag == "6"
    assert "request not valid" in raised.value.message


def test_a_200_that_is_not_json_is_unreadable_rather_than_empty():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MINT:
            return httpx.Response(
                200, headers={"set-cookie": f"{SESSION_COOKIE}=s; Path=/"}
            )
        return httpx.Response(200, text="<html>portal</html>")

    session = PortalSession(BASE, MINT, transport=httpx.MockTransport(handler))
    with pytest.raises(FeedUnreadable):
        feed.read_page(session, offset=0)


def test_the_feed_module_does_not_import_a_browser():
    source = Path(__file__).resolve().parents[1] / "app" / "discovery" / "feed.py"
    text = source.read_text(encoding="utf-8").lower()
    assert "import playwright" not in text
    assert "from playwright" not in text
