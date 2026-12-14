"""The portal session: one mint, one 401 rule, no browser.

These tests pin the contract the discovery phases rely on:

* a cold client asks for a session before its first call, and the call carries
  the cookie;
* a 401 means the session died, so it is re-minted once and the call repeated;
* a second 401 is an outage and is raised, not retried into a storm;
* a portal that answers without issuing a cookie is refused up front, because
  every later call would fail one at a time and look like a permissions bug;
* the session id is never logged, never returned and never written down.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from app.discovery.portal import PortalSession, PortalUnavailable, SESSION_COOKIE

BASE = "https://etenders.gov.in"
MINT = "/nggepnic_home_service/home/getToken"
LIST = "/nggepnic_home_service/activesearch/active-tender-list"


def _mint_response(token: str) -> httpx.Response:
    return httpx.Response(
        200,
        text="Server is up",
        headers={"set-cookie": f"{SESSION_COOKIE}={token}; Path=/; HttpOnly"},
    )


class Portal:
    """A fake portal that mints on demand and can be told to expire a session."""

    def __init__(self) -> None:
        self.tokens: list[str] = []
        self.calls: list[httpx.Request] = []
        self.issued = 0
        self.expired = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.url.path == MINT:
            self.issued += 1
            token = f"session-{self.issued}"
            self.tokens.append(token)
            self.expired = False
            return _mint_response(token)
        if self.expired or not request.headers.get("cookie", "").startswith(SESSION_COOKIE):
            return httpx.Response(401, json={"flag": "6"})
        return httpx.Response(200, json={"tenderDetailListDto": [], "tendersCount": 0})

    def session(self) -> PortalSession:
        return PortalSession(BASE, MINT, transport=httpx.MockTransport(self.handler))


def test_a_cold_client_mints_before_its_first_call_and_sends_the_cookie():
    portal = Portal()
    with portal.session() as session:
        response = session.post(LIST, json={"limit": "70", "offset": 0})

    assert response.status_code == 200
    assert portal.issued == 1
    assert [call.url.path for call in portal.calls] == [MINT, LIST]
    assert portal.calls[1].headers["cookie"].startswith(f"{SESSION_COOKIE}=session-1")


def test_a_dead_session_is_reminted_once_and_the_call_repeated():
    portal = Portal()
    with portal.session() as session:
        session.mint()  # open a session and then let it expire
        portal.expired = True
        response = session.post(LIST, json={"offset": 0})

    assert response.status_code == 200
    assert portal.issued == 2
    # The retry carries the *new* session, not the dead one.
    assert portal.calls[-1].headers["cookie"].startswith(f"{SESSION_COOKIE}=session-2")
    assert len({cookie for cookie in portal.tokens}) == 2


def test_a_second_401_is_an_outage_and_is_raised():
    portal = Portal()

    def always_401(request: httpx.Request) -> httpx.Response:
        portal.calls.append(request)
        if request.url.path == MINT:
            return _mint_response("session-x")
        return httpx.Response(401, json={"flag": "6"})

    session = PortalSession(BASE, MINT, transport=httpx.MockTransport(always_401))
    with pytest.raises(PortalUnavailable, match="401 twice"):
        session.post(LIST)
    # one mint, one call, one re-mint, one call: no loop.
    assert len(portal.calls) == 4


def test_a_mint_without_a_cookie_is_refused_and_says_so():
    def no_cookie(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="Server is up")

    session = PortalSession(BASE, MINT, transport=httpx.MockTransport(no_cookie))
    with pytest.raises(PortalUnavailable, match="without issuing a session cookie"):
        session.post(LIST)


def test_a_refused_mint_is_reported_with_its_status():
    def refused(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    session = PortalSession(BASE, MINT, transport=httpx.MockTransport(refused))
    with pytest.raises(PortalUnavailable, match="503"):
        session.get(LIST)


def test_an_error_the_caller_must_handle_is_returned_untouched():
    """A flag 3 is the meter, not a dead session: it is not retried here."""

    def limited(request: httpx.Request) -> httpx.Response:
        if request.url.path == MINT:
            return _mint_response("session-1")
        return httpx.Response(
            400,
            json={
                "status-code": 400,
                "flag": "3",
                "error": "limit reached",
                "error-details": {"captcha": "Limit reached"},
            },
        )

    session = PortalSession(BASE, MINT, transport=httpx.MockTransport(limited))
    response = session.post(LIST, json={"offset": 70})
    assert response.status_code == 400
    assert response.json()["flag"] == "3"


def test_the_session_id_never_appears_in_an_error_message():
    def broken(request: httpx.Request) -> httpx.Response:
        if request.url.path == MINT:
            return _mint_response("SECRET-SESSION-VALUE")
        raise httpx.ConnectError("refused")

    session = PortalSession(BASE, MINT, transport=httpx.MockTransport(broken))
    with pytest.raises(Exception) as raised:
        session.post(LIST)
    assert "SECRET-SESSION-VALUE" not in str(raised.value)


def test_the_client_has_no_browser_dependency():
    """The sweep must run in an install that never carries Playwright."""
    source = Path(__file__).resolve().parents[1] / "app" / "discovery" / "portal.py"
    text = source.read_text(encoding="utf-8").lower()
    assert "import playwright" not in text
    assert "from playwright" not in text


def test_from_settings_carries_the_base_url_and_the_mint_path():
    class FakeSettings:
        portal_base_url = "https://example.test/"
        portal_mint_path = "/svc/getToken"
        portal_timeout_seconds = 5

    session = PortalSession.from_settings(FakeSettings())
    try:
        assert session.base_url == "https://example.test"
        assert session.mint_path == "/svc/getToken"
        assert session._client.timeout.read == 5
    finally:
        session.close()

# -- the base URL is an origin, not an address bar -------------------------- #


def test_the_base_url_keeps_only_the_origin():
    """Pasting the page address must not turn a route into a path prefix.

    ``https://etenders.gov.in/#/ActiveTenders`` is the app's own page route: the
    fragment never reaches the server, so it happens to be harmless, while a
    pasted ``/eprocure`` would silently prefix every endpoint the client asks
    for. Every portal path is its own setting, so only scheme and host survive.
    """

    from app.core.settings import Settings

    for given in (
        "https://etenders.gov.in/#/ActiveTenders",
        "https://etenders.gov.in/eprocure",
        "https://etenders.gov.in/",
    ):
        assert Settings(
            _env_file=None, portal_base_url=given
        ).portal_base_url == "https://etenders.gov.in"


def test_a_base_url_without_a_host_is_refused():
    from pydantic import ValidationError

    from app.core.settings import Settings

    with pytest.raises(ValidationError):
        Settings(_env_file=None, portal_base_url="etenders.gov.in")
