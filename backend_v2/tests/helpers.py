from __future__ import annotations

import json
from pathlib import Path


def signup(
    client,
    fake_email,
    *,
    email: str,
    company_name: str = "Acme Infra",
    password: str | None = "secret123",
    full_name: str | None = "Asha Rao",
) -> str:
    response = client.post(
        "/api/auth/register",
        json={
            "email": email,
            "company_name": company_name,
            "full_name": full_name,
            "password": password,
        },
    )
    assert response.status_code == 202, response.text
    return fake_email.codes[-1][1]


def verify(
    client,
    fake_email,
    *,
    email: str,
    company_name: str = "Acme Infra",
    password: str | None = "secret123",
) -> dict:
    code = signup(
        client, fake_email, email=email, company_name=company_name, password=password
    )
    response = client.post(
        "/api/auth/verify-otp",
        json={"email": email, "code": code, "purpose": "signup"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}

# --------------------------------------------------------------------------- #
# The portal feed fake
# --------------------------------------------------------------------------- #

#: The listing endpoint and the session mint, as the portal serves them.
MINT_PATH = "/nggepnic_home_service/home/getToken"
LIST_PATH = "/nggepnic_home_service/activesearch/active-tender-list"
CAPTCHA_PATH = "/nggepnic_home_service/captcha/generate"


def feed_row(
    tender_id: str,
    *,
    title: str = "Construction of a road",
    work_item_id: str | None = None,
    chain: str = "NHAI||Ministry of Road Transport and Highways",
    closing: str = "31-Dec-2026 06:00 PM",
    published: str = "01-Dec-2026 10:00 AM",
    value: str = "1,23,45,678.00",
    show_value: object = True,
    reference: str = "NHAI/ROC/2026/1",
) -> dict:
    """One listing row, shaped exactly like the portal's own feed objects."""

    return {
        "id": work_item_id or f"item-{tender_id}",
        "tenderId": tender_id,
        "tenderRefNo": reference,
        "publishDate": published,
        "closingDate": closing,
        "openingDate": "10-Dec-2026 11:00 AM",
        "tenderTitle": title,
        "orgChain": chain,
        "tenderValue": value,
        "showTenderValue": show_value,
        "twoStageTender": "No",
    }


#: The captcha image is a PNG signature plus filler: what is under test is the
#: protocol around the picture, not the picture.
CAPTCHA_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


class FakeListingPortal:
    """Serves listing pages from a fixed list and can refuse chosen offsets.

    It mints a session on ``getToken`` like the real portal, so a test that
    uses it exercises the same cookie path as production.
    """

    def __init__(self, rows: list[dict], *, needs_answer_first: bool = False) -> None:
        self.rows = rows
        self.calls: list[dict] = []
        self.limit_offsets: set[int] = set()
        self.rejected_offsets: set[int] = set()
        self.captcha_draws = 0
        #: Model the portal's server-side challenge, which is what it checks:
        #: a drawn picture is a pending challenge, and an accepted answer opens
        #: a budget of listing calls. Off by default so a test that only cares
        #: about paging does not have to carry one.
        self.needs_answer_first = needs_answer_first
        self._challenge = False
        self._open = False
        #: What the listing says its corpus size is. ``None`` states the real
        #: length; a number is stated as-is, so a test can reproduce the live
        #: portal's ``0`` (count not asked for) without changing the rows.
        self.count: int | None = None

    def handler(self, request):
        import json

        import httpx

        if request.url.path == MINT_PATH:
            # A new session starts with no picture: the challenge lives in the
            # session, so a fresh mint is a clean slate.
            self._challenge = False
            self._open = False
            return httpx.Response(
                200,
                text="Server is up",
                headers={"set-cookie": "JSESSIONID=session-1; Path=/"},
            )
        if request.url.path == CAPTCHA_PATH:
            self.captcha_draws += 1
            # Drawing is what puts a challenge in the portal's own session.
            self._challenge = True
            return httpx.Response(
                200, content=CAPTCHA_PNG, headers={"content-type": "image/png"}
            )
        body = json.loads(request.content or b"{}")
        self.calls.append(body)
        offset = int(body["offset"])
        limit = int(body["limit"])
        sent = "captcha" in body
        if sent:
            # An answer spends the picture it was drawn for, and a wrong one
            # destroys it. A right one opens the listing until the budget is
            # gone.
            self._challenge = False
            self._open = offset not in self.rejected_offsets
            if offset in self.rejected_offsets:
                return httpx.Response(
                    400,
                    json={"status-code": 400, "flag": "1", "error": "invalid captcha"},
                )
        else:
            if self._challenge:
                # A picture is pending in this session and the call carried no
                # answer: the live portal answers "invalid Captcha." here, which
                # means an answer is needed, never that one was wrong.
                return httpx.Response(
                    400,
                    json={
                        "status-code": 400,
                        "flag": "1",
                        "error": "VALIDATION FAILED",
                        "error-details": {"captcha": "invalid Captcha."},
                    },
                )
            if self.needs_answer_first and not self._open:
                return httpx.Response(
                    400,
                    json={
                        "status-code": 400,
                        "flag": "5",
                        "error": "captcha not found in server session",
                    },
                )
            if offset in self.limit_offsets or offset in self.rejected_offsets:
                # The offset wants an answer and this session has drawn none:
                # the portal asks for one before it will list anything.
                self._open = False
                return httpx.Response(
                    400,
                    json={
                        "status-code": 400,
                        "flag": "3",
                        "error": "limit reached",
                        "error-details": {"captcha": "Limit reached"},
                    },
                )
        page = self.rows[offset : offset + limit]
        return httpx.Response(
            200,
            json={
                "tenderDetailListDto": page,
                "tendersCount": len(self.rows) if self.count is None else self.count,
            },
        )

    def session(self, base: str = "https://etenders.gov.in"):
        import httpx

        from app.discovery.portal import PortalSession

        return PortalSession(base, MINT_PATH, transport=httpx.MockTransport(self.handler))

    @property
    def listing_calls(self) -> list[dict]:
        return self.calls


# --------------------------------------------------------------------------- #
# The portal detail fake
# --------------------------------------------------------------------------- #

DETAIL_PATH = "/nggepnic_home_service/home/tender-info-details"
DETAIL_MORE_PATH = "/nggepnic_home_service/home/tender-info-details-view-more"

FIXTURES = Path(__file__).parent / "fixtures" / "portal"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def detail_payload(work_item_id: str = "jq2dnBMqPtfqDiSOSfaOQw") -> dict:
    """The recorded detail response, addressed to whatever work item we ask for."""

    payload = _fixture("tender-info-details.json")
    payload["tenderDetails"]["id"] = work_item_id
    return payload


def qualification_payload() -> dict:
    return _fixture("tender-info-details-view-more.json")


class FakeDetailPortal:
    """Serves the two detail calls, and can refuse or blank either one.

    The recorded body is a real portal answer, so a test that uses this
    exercises the same field names and the same traps (``"NA"``, a string
    ``showTenderValue``, a numeric pincode) as production.
    """

    def __init__(
        self,
        *,
        detail: dict | None = None,
        more: object = "__recorded__",
        refuse_detail: bool = False,
        refuse_more: bool = False,
        tender_ids: dict[str, str] | None = None,
    ) -> None:
        self.detail = detail
        self.more = more
        self.refuse_detail = refuse_detail
        self.refuse_more = refuse_more
        #: Work item id -> the ``tenderId`` the portal answers with. A real
        #: portal answers for the notice it was asked about, and the corpus
        #: checks that agreement, so a fake that always answered one tender
        #: would look like a mismatch.
        self.tender_ids = tender_ids or {}
        self.calls: list[dict] = []

    def handler(self, request):
        import json

        import httpx

        if request.url.path == MINT_PATH:
            return httpx.Response(
                200,
                text="Server is up",
                headers={"set-cookie": "JSESSIONID=session-1; Path=/"},
            )
        if request.url.path == CAPTCHA_PATH:
            return httpx.Response(
                200, content=CAPTCHA_PNG, headers={"content-type": "image/png"}
            )
        body = json.loads(request.content or b"{}")
        self.calls.append({"path": request.url.path, **body})
        work_item_id = str(body.get("workItemId") or "")
        if request.url.path == DETAIL_PATH:
            if self.refuse_detail:
                return httpx.Response(
                    400,
                    json={"status-code": 400, "flag": "3", "error": "limit reached"},
                )
            payload = self.detail or detail_payload(work_item_id)
            expected = self.tender_ids.get(work_item_id)
            if expected:
                payload = json.loads(json.dumps(payload))
                payload["tenderDetails"]["tenderId"] = expected
            return httpx.Response(200, json=payload)
        if request.url.path == DETAIL_MORE_PATH:
            if self.refuse_more:
                return httpx.Response(
                    400,
                    json={"status-code": 400, "flag": "3", "error": "limit reached"},
                )
            payload = (
                qualification_payload()
                if self.more == "__recorded__"
                else self.more
            )
            return httpx.Response(200, json=payload)
        return httpx.Response(404, json={"error": "no such endpoint"})

    def session(self, base: str = "https://etenders.gov.in"):
        import httpx

        from app.discovery.portal import PortalSession

        return PortalSession(base, MINT_PATH, transport=httpx.MockTransport(self.handler))

    @property
    def detail_calls(self) -> list[dict]:
        return [call for call in self.calls if call["path"] == DETAIL_PATH]


class FakePortal:
    """One portal serving both the metered listing and the free detail.

    The two fakes above each own one half of the API. This composes them so a
    test can drive a whole nightly pass — listing first, detail after — against
    one session, exactly as production does.
    """

    def __init__(
        self,
        rows: list[dict],
        *,
        detail: dict | None = None,
        refuse_detail: bool = False,
        tender_ids: dict[str, str] | None = None,
    ) -> None:
        self.listing = FakeListingPortal(rows)
        self.details = FakeDetailPortal(
            detail=detail, refuse_detail=refuse_detail, tender_ids=tender_ids
        )

    def handler(self, request):
        if request.url.path == LIST_PATH:
            return self.listing.handler(request)
        return self.details.handler(request)

    def session(self, base: str = "https://etenders.gov.in"):
        import httpx

        from app.discovery.portal import PortalSession

        return PortalSession(base, MINT_PATH, transport=httpx.MockTransport(self.handler))

    @property
    def detail_calls(self) -> list[dict]:
        return self.details.detail_calls

    @property
    def listing_calls(self) -> list[dict]:
        return self.listing.calls
