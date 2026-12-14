"""The portal's JSON API as a client — not a browser and not a page walk.

GePNIC 2.x is a single-page app, but everything it shows comes from a handful
of plain JSON endpoints, and the browser is only a convenience on top of them:

* ``GET /nggepnic_home_service/home/getToken`` needs no session and answers
  ``Server is up`` while issuing a ``JSESSIONID`` cookie. That one call is the
  whole entry ticket.
* Every other call is ordinary HTTP carrying that cookie. The captcha image
  answered 200 from a plain HTTP client holding the cookie and 401 without it,
  so the guard is the session cookie, not a browser fingerprint.
* Nothing here imports Playwright, and nothing here drives a page. Clicking the
  portal's ``View`` button costs a listing call on the way back (the SPA
  re-mounts and re-lists), which is exactly the cost this module exists to
  avoid: the row already carries the ids, and the detail is a POST by id.

A ``401`` means the session died — servlet sessions expire on an idle timer —
and it is never a wrong captcha answer. So the rule is narrow and absolute:
re-mint on 401, never mint because the listing allowance ran out (that is
``flag "3"``, and it is answered, not dodged). Resetting the meter by minting
a new session would be defeating the portal's throttle rather than respecting
it, and this client must not be able to do it by accident.

The session id is a live credential: it is never logged, never returned to a
caller and never written to the database.
"""

from __future__ import annotations

import time
from typing import Any

import httpx

# The cookie the portal issues and the only credential the API accepts.
SESSION_COOKIE = "JSESSIONID"

#: The picture of the challenge. ``cd`` is a cache buster, nothing more.
CAPTCHA_PATH = "/nggepnic_home_service/captcha/generate"

# A plausible browser a person would be using. The cookie is what authorises a
# call, so this is ordinary politeness rather than disguise: no fingerprint is
# being imitated and no challenge is being bypassed.
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-IN,en;q=0.9",
    "Referer": "https://etenders.gov.in/",
}


class PortalUnavailable(RuntimeError):
    """The portal could not be reached, or would not issue a session.

    A refusal is reported, never retried into a loop: a portal that keeps
    answering without a session is down for our purposes, and hammering it is
    how a client gets blocked.
    """


class PortalSession:
    """One portal session: a cookie jar, a mint call and a 401 rule.

    The client is synchronous because every caller (jobs, the sweep, the CLI)
    is synchronous, and httpx's sync client is the one whose cookies behave
    predictably under a mock transport in tests.
    """

    def __init__(
        self,
        base_url: str,
        mint_path: str,
        *,
        timeout: float = 30.0,
        headers: dict[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.mint_path = mint_path
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            follow_redirects=True,
            headers={**DEFAULT_HEADERS, **(headers or {})},
            transport=transport,
        )

    # -- lifecycle -------------------------------------------------------- #

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "PortalSession":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    @classmethod
    def from_settings(cls, settings: Any) -> "PortalSession":
        return cls(
            settings.portal_base_url,
            settings.portal_mint_path,
            timeout=settings.portal_timeout_seconds,
        )

    # -- the session ------------------------------------------------------ #

    @property
    def has_session(self) -> bool:
        return any(cookie.name == SESSION_COOKIE for cookie in self._client.cookies.jar)

    def mint(self) -> None:
        """Ask the portal for a session and keep the cookie it hands back.

        The jar is emptied first so ``has_session`` describes the cookie the
        portal just issued rather than a dead one we carried in. If the portal
        answers without a cookie, that is a refusal and it is raised, because
        every later call would fail one at a time and read as a permissions
        bug.
        """
        self._client.cookies = httpx.Cookies()
        response = self._client.get(self.mint_path)
        if response.status_code >= 400:
            raise PortalUnavailable(
                f"the portal refused the session request ({response.status_code})"
            )
        if not self.has_session:
            raise PortalUnavailable(
                "the portal answered the session request without issuing a session cookie"
            )

    def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Send one call, minting a session first and again after a 401.

        Exactly one re-mint is attempted. A second 401 means the portal will
        not accept a fresh session either, and looping over that would turn an
        outage into a request storm.
        """
        if not self.has_session:
            self.mint()
        response = self._client.request(method, path, **kwargs)
        if response.status_code != 401:
            return response
        self.mint()
        response = self._client.request(method, path, **kwargs)
        if response.status_code == 401:
            raise PortalUnavailable(
                "the portal refused a freshly minted session (401 twice)"
            )
        return response

    def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    # -- the captcha picture ---------------------------------------------- #

    def captcha(self, *, stamp: int | None = None) -> bytes:
        """Draw one captcha image, with the session cookie attached.

        Drawing is free and is not an answer: the picture is what a human (or
        the development reader) is shown. ``cd`` is only a cache buster, so the
        millisecond clock keeps the image fresh rather than reusing a cached
        one; a stale value is not rejected by the portal.
        """

        response = self.get(
            CAPTCHA_PATH,
            params={"cd": int(stamp if stamp is not None else time.time() * 1000)},
            headers={"Accept": "image/*,*/*;q=0.8"},
        )
        if response.status_code >= 400:
            raise PortalUnavailable(
                f"the portal refused the captcha image ({response.status_code})"
            )
        body = response.content
        # A PNG signature is the cheap honesty check: a login page or an error
        # page served as HTML must not be handed to a reader as a picture.
        if not body.startswith(b"\x89PNG"):
            raise PortalUnavailable(
                "the portal answered the captcha request without a PNG image"
            )
        return body
