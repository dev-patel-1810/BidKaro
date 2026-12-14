"""One tender's detail — the half of the portal's API that costs nothing.

The listing is metered: ``flag "3"`` after a handful of calls, answered by a
captcha. The detail is not. ``POST /home/tender-info-details`` with
``{"workItemId": row.id}`` answered 200 from a bare HTTP client holding the
session cookie, from two different pages, and never drew a captcha. Its
``-view-more`` twin behaves the same way. So depth is free and the corpus can
afford it — once per tender.

Three things this module refuses to do, because each one would invent data:

* **Guess a field the payload does not state.** ``preQualDetails`` is
  ``"Please refer Tender documents."`` on a tender whose qualification fields
  are all null. That sentence is a pointer, not a criterion, so it is recorded
  as *the portal did not state it* rather than parsed into an empty
  qualification.
* **Read ``"NA"`` as a value.** The portal uses it for a date, a percentage and
  a place. It is absence everywhere, and a date column holding ``"NA"`` must
  read as no date, never as the first of January.
* **Let the document *list* imply the document *bytes*.** ``nitDocuments`` and
  ``workItemDocuments`` name every file with a ``docCode``, a size and a
  signer. That list is free. Fetching a file costs one captcha *per file* and
  belongs to a different slice; nothing here downloads anything.

The detail is also the only place the portal states the time of day. The
listing row says ``17-Dec-2026`` and is anchored at noon UTC so the calendar
day survives an IST display; the detail says ``17-Dec-2026 03:00 PM``, which is
a real instant in IST. When both are known, the stated time wins — see the
placeholder rule in ``app.repositories.corpus``.

``fetch`` reads both calls, but treats the content as the part that must
succeed: a ``-view-more`` that is refused or unreadable is reported and the
content is still stored. Qualification is the residual half, not the tender.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from app.discovery import tender_extraction as extraction
from app.discovery.portal import PortalSession, PortalUnavailable

#: The page posts to ``/home/tender-info-details``; the service root is the same
#: one every other call lives under. It is a setting as well, so a portal that
#: moves its root is a value, not a code change.
DETAIL_PATH = "/nggepnic_home_service/home/tender-info-details"
DETAIL_MORE_PATH = "/nggepnic_home_service/home/tender-info-details-view-more"

#: The portal's clock. India has no daylight saving, so a fixed offset is the
#: correct answer and needs no tz database on the host — which matters because
#: Windows does not ship one.
IST = timezone(timedelta(hours=5, minutes=30), "IST")

#: The portal's own way of writing "there is nothing here". ``"NA"`` appears as
#: a date, a percentage and a place; all three mean the field was left blank.
ABSENT = frozenset({"", "na", "n/a", "-", "--", "none", "null", "not applicable", "nil"})

#: The qualification blocks ``-view-more`` carries. When every one of them is
#: null or empty the portal has not stated the criteria, whatever
#: ``preQualDetails`` says.
QUALIFICATION_KEYS: dict[str, str] = {
    "service_experience": "requiredServiceExperienceDetails",
    "work_experience": "requiredWorkExperienceDetails",
    "resources": "requiredResourceDetails",
    "working_capital": "requiredWorkingCapitals",
    "turnover": "requiredTurnoverDetails",
    "bid_capacity": "requiredBidCapacity",
    "other_factors": "otherFactorDetails",
    "qcbs": "viewGteQcbsDetails",
    "stage_two_dates": "stageTwoCriticalDates",
}

_TIME = re.compile(r"(\d{1,2}):(\d{2})\s*([AaPp]\.?[Mm]\.?)")
_CLOCK = re.compile(r"(\d{1,2}):(\d{2})")
#: A date as the portal writes it, with or without a clock after it. The whole
#: string is not handed to the date parser: ``"10-Dec-2026 01:30 PM"`` is a date
#: and a time, and only the first half is a date token.
_DATE = re.compile(
    r"\d{1,2}[-/.][A-Za-z]{3,9}[-/.]\d{4}"
    r"|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}"
    r"|\d{4}-\d{1,2}-\d{1,2}"
)
#: A file extension the portal printed in the name itself.
_EXTENSION = re.compile(r"(\.[A-Za-z0-9]{2,5})$")


# --------------------------------------------------------------------------- #
# Reading the payload
# --------------------------------------------------------------------------- #


class DetailRefused(RuntimeError):
    """The portal refused the detail call and said so in the body."""

    def __init__(
        self,
        *,
        status: int,
        flag: str | None,
        message: str,
        work_item_id: str,
    ) -> None:
        self.status = status
        self.flag = flag
        self.message = message
        self.work_item_id = work_item_id
        super().__init__(
            f"the portal refused the detail for {work_item_id} "
            f"(status {status}, flag {flag or 'none'}): {message}"
        )


class DetailLimited(DetailRefused):
    """``flag "3"``: the allowance ran out, which the detail has never shown.

    It is a refusal like any other and never a reason to mint a second session:
    the caller answers a captcha and asks for the same work item again, exactly
    as the listing does.
    """


class DetailUnreadable(RuntimeError):
    """The portal answered something that is not a tender detail."""


class DetailMismatch(RuntimeError):
    """The payload describes a different tender than the one that was asked for.

    This is a bug in the caller, not a fact about the tender, so it is raised
    rather than stored: a detail filed under the wrong tender would make every
    later citation point at the wrong notice.
    """


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return ""
    return extraction.normalize_text(str(value))


def stated(value: Any) -> str | None:
    """The portal's text, or ``None`` when it is the portal's way of saying blank."""

    text = _text(value)
    return None if text.casefold() in ABSENT else text


def flag(value: Any) -> bool | None:
    """A portal boolean, which arrives as ``true``, ``"true"``, ``"Yes"`` or ``1``."""

    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().casefold()
    if text in {"true", "yes", "y", "1"}:
        return True
    if text in {"false", "no", "n", "0"}:
        return False
    return None


def amount(value: Any) -> Decimal | None:
    """A money cell as a number. Zero and ``"NA"`` are no value."""

    text = stated(value)
    if text is None:
        return None
    match = re.search(r"\d[\d,]*(?:\.\d+)?", text)
    if not match:
        return None
    try:
        parsed = Decimal(match.group(0).replace(",", ""))
    except InvalidOperation:
        return None
    return parsed if parsed > 0 else None


def integer(value: Any) -> int | None:
    text = stated(value)
    if text is None:
        return None
    match = re.search(r"-?\d+", text)
    return int(match.group(0)) if match else None


def when(value: Any) -> datetime | None:
    """A portal timestamp as an instant, in IST.

    The date part is read by the same parser the listing uses, so one spelling
    table governs the whole portal. The time is optional: a date with no clock
    becomes midnight in IST, which is what the portal means by a bare date.
    """

    text = stated(value)
    if text is None:
        return None
    token = _DATE.search(text)
    if token is None:
        return None
    day = extraction.parse_date_token(token.group(0))
    if day is None:
        return None
    hour, minute = 0, 0
    match = _CLOCK.search(text)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        meridiem = _TIME.search(text)
        if meridiem is not None:
            marker = meridiem.group(3).replace(".", "").casefold()
            if marker == "pm" and hour < 12:
                hour += 12
            elif marker == "am" and hour == 12:
                hour = 0
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    return datetime.combine(day, time(hour, minute), tzinfo=IST)


def _has_content(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return stated(value) is not None
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


# --------------------------------------------------------------------------- #
# The parsed detail
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class DetailFile:
    """One file the portal lists. A ``docCode`` is what a download needs.

    ``filename`` is ``None`` for a cover document, because the portal names the
    cover by an opaque ``coverNo`` and gives no file name for it. An unnamed
    file is stored unnamed rather than given an invented one.
    """

    doc_code: str
    filename: str | None
    doc_type: str | None
    source: str
    description: str | None = None
    size_kb: float | None = None
    signer: str | None = None
    signed_on: str | None = None
    cover_no: int | None = None
    cover_type: str | None = None
    zip_name: str | None = None

    def as_row(self) -> dict[str, Any]:
        return {
            "doc_code": self.doc_code,
            "filename": self.filename,
            "doc_type": self.doc_type,
            "source": self.source,
            "description": self.description,
            "size_kb": self.size_kb,
            "signer": self.signer,
            "signed_on": self.signed_on,
            "cover_no": self.cover_no,
            "cover_type": self.cover_type,
            "zip_name": self.zip_name,
        }


@dataclass(slots=True)
class DetailCover:
    """One cover the portal expects, with the document type it wants in it."""

    cover_no: int
    cover_type: str | None
    doc_type: str | None
    description: str | None

    def as_row(self) -> dict[str, Any]:
        return {
            "cover_no": self.cover_no,
            "doc_type": self.doc_type,
            "description": self.description,
        }


@dataclass(slots=True)
class DetailRead:
    """One tender detail, parsed but not yet stored."""

    work_item_id: str
    portal_tender_id: str | None
    reference: str | None
    title: str | None
    #: Only keys that are columns on ``tenders``. Everything else lives in
    #: ``content``, so a field is never invented to fill a column.
    values: dict[str, Any] = field(default_factory=dict)
    content: dict[str, Any] = field(default_factory=dict)
    files: list[DetailFile] = field(default_factory=list)
    covers: list[DetailCover] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)
    qualification: dict[str, Any] | None = None
    qualification_stated: bool = False
    raw_qualification: dict[str, Any] | None = None

    @property
    def file_count(self) -> int:
        return len(self.files)


def _extension(filename: str | None) -> str | None:
    """The type a file name states. ``Tendernotice_1.pdf`` is a ``.pdf``.

    The portal does not always send ``docType`` on an NIT document, but it
    always sends the name; the extension is a fact printed in that name, not a
    guess about the content.
    """

    if not filename:
        return None
    match = _EXTENSION.search(filename.strip())
    return match.group(1).lower() if match else None


def _files(
    rows: Any,
    *,
    source: str,
    cover: DetailCover | None = None,
) -> list[DetailFile]:
    files: list[DetailFile] = []
    if not isinstance(rows, list):
        return files
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = stated(row.get("docCode"))
        if not code:
            # A file with no code cannot be asked for, so it is not a file we
            # can offer; counting it would promise a download that cannot run.
            continue
        size = stated(row.get("docSize"))
        filename = stated(row.get("documentName"))
        doc_type = _extension(filename) or stated(row.get("docType"))
        if doc_type is not None and not doc_type.startswith("."):
            doc_type = f".{doc_type}"
        files.append(
            DetailFile(
                doc_code=code,
                filename=filename,
                doc_type=doc_type.lower() if doc_type else None,
                source=source,
                description=stated(row.get("description")),
                size_kb=_size(size),
                signer=stated(row.get("signedBy")),
                signed_on=stated(row.get("signedDate")),
                cover_no=cover.cover_no if cover is not None else None,
                cover_type=cover.cover_type if cover is not None else None,
                zip_name=stated(row.get("zipDocumentName")),
            )
        )
    return files


def _size(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value), 2)
    except ValueError:
        return None


def _covers(rows: Any) -> tuple[list[DetailCover], list[DetailFile]]:
    covers: list[DetailCover] = []
    files: list[DetailFile] = []
    if not isinstance(rows, list):
        return covers, files
    for position, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            continue
        documents = row.get("documentDTOList") or []
        cover_no = integer(row.get("sno")) or position
        first = documents[0] if isinstance(documents, list) and documents else {}
        if not isinstance(first, dict):
            first = {}
        cover = DetailCover(
            cover_no=cover_no,
            cover_type=stated(row.get("coverType")),
            doc_type=stated(first.get("docType")),
            description=stated(first.get("coverDesc")),
        )
        covers.append(cover)
        for document in documents if isinstance(documents, list) else []:
            if not isinstance(document, dict):
                continue
            named = dict(document)
            # The cover's own document list names the file by ``coverNo`` (an
            # opaque id) and gives no file name; the download still takes the
            # code, so it is kept as an unnamed ref.
            if not named.get("docCode") and named.get("coverNo"):
                named["docCode"] = named.get("coverNo")
            files.extend(_files([named], source="cover", cover=cover))
    return covers, files


def _dedupe(files: list[DetailFile]) -> list[DetailFile]:
    """One row per ``docCode``: the code is the file's identity, not its listing.

    The portal can name the same file in two blocks (a cover and the work item);
    storing it twice would offer the same download twice and cost a captcha for
    each copy.
    """

    seen: set[str] = set()
    unique: list[DetailFile] = []
    for file in files:
        if file.doc_code in seen:
            continue
        seen.add(file.doc_code)
        unique.append(file)
    return unique


def _refers_to_documents(text: str | None) -> bool:
    """Whether a prequalification field is a pointer rather than a criterion."""

    if not text:
        return False
    lowered = text.casefold()
    return len(lowered) < 160 and "refer" in lowered and (
        "document" in lowered or "nit" in lowered or "tender" in lowered
    )


def parse_detail(payload: Any, *, work_item_id: str) -> DetailRead:
    """One ``tender-info-details`` body as a detail, or an error.

    Only the two blocks this repository has ever seen are demanded
    (``tenderDetails`` and ``tenderOtherInfo``); everything inside them is read
    defensively, because a field the portal adds or drops is not a reason to
    lose the tender.
    """

    if not isinstance(payload, dict):
        raise DetailUnreadable(
            f"the detail response was {type(payload).__name__}, not an object"
        )
    details = payload.get("tenderDetails")
    if not isinstance(details, dict):
        raise DetailUnreadable("the detail response carried no tenderDetails")

    other = payload.get("tenderOtherInfo")
    if not isinstance(other, dict):
        other = {}
    work = other.get("tenderWorkItemDetails")
    work = work if isinstance(work, dict) else {}
    basic = other.get("tenderBasicDetails")
    basic = basic if isinstance(basic, dict) else {}
    dates = other.get("tenderCriticalDates")
    dates = dates if isinstance(dates, dict) else {}
    fees = other.get("tenderFeeDetails")
    fees = fees if isinstance(fees, dict) else {}
    emd = other.get("emdfeeDetails")
    emd = emd if isinstance(emd, dict) else {}
    officer = other.get("tenderInvitingAuthority")
    officer = officer if isinstance(officer, dict) else {}

    notes: list[str] = []

    answered_for = stated(details.get("id"))
    if answered_for and answered_for != work_item_id:
        raise DetailMismatch(
            f"asked for work item {work_item_id}, the portal answered for {answered_for}"
        )

    portal_tender_id = extraction.normalize_tender_id(stated(details.get("tenderId")))
    reference = stated(details.get("tenderRefNo"))
    chain = stated(details.get("orgChain"))
    title = stated(details.get("tenderTitle")) or stated(work.get("tenderTitle"))
    if not title:
        # A detail with no title describes nothing, and the corpus already has
        # the listing row's title; the caller keeps what it had.
        notes.append("The detail stated no work title.")

    authority = None
    if chain:
        authority = extraction.normalize_text(chain.split("||", 1)[0]) or None

    value: Decimal | None = None
    if flag(work.get("showTenderValue")) is False:
        notes.append("The portal hides the tender value on this notice.")
    else:
        value = amount(work.get("tenderValue"))

    location = stated(work.get("location"))
    pincode = stated(work.get("pincode"))
    closing = when(dates.get("bidSubEndDate"))
    published = when(dates.get("publishDate")) or when(basic.get("publishDate"))
    opening = when(dates.get("bidOpeningDate"))
    category = stated(work.get("productCategory"))

    if closing is None:
        notes.append("The detail stated no bid submission end date.")

    values: dict[str, Any] = {
        "work_title": title[:400] if title else None,
        "reference": reference,
        "authority": authority,
        "organisation_chain": chain,
        "location": location,
        "region": location,
        "value_amount": value,
        "closing_at": closing,
        "published_at": published,
        "work_type": category,
    }

    covers, cover_files = _covers(other.get("tenderCoverDocuments"))
    files = _dedupe(
        _files(other.get("nitDocuments"), source="nit")
        + _files(other.get("workItemDocuments"), source="work_item")
        + _files(other.get("ndaDocuments"), source="nda")
        + _files(other.get("preBidMeetingDocuments"), source="pre_bid")
        + cover_files
    )
    unnamed = sum(1 for file in files if not file.filename)
    if unnamed:
        notes.append(
            f"{unnamed} cover document(s) were listed without a file name; "
            "they are stored unnamed rather than given an invented one."
        )

    instruments = [
        stated(row.get("paymentInstrument"))
        for block in ("offlinePayments", "onlineBankers")
        for row in (other.get(block) or [])
        if isinstance(row, dict)
    ]

    content: dict[str, Any] = {
        "work_item_id": work_item_id,
        "portal": {
            "tender_id": portal_tender_id,
            "tender_basic_id": stated(details.get("tenderBasicId")),
            "reference": reference,
            "title": title,
            "organisation_chain": chain,
            "stage": stated(details.get("tenderStage")),
            "status": stated(details.get("tenderStatus")),
            "form_of_contract": stated(details.get("formOfContract")),
            "packet_number": integer(details.get("packetNumber")),
            "tender_type": stated(basic.get("tenderType")),
            "tender_category": stated(basic.get("tenderCategory")),
            "payment_mode": stated(basic.get("paymentMode")),
            "no_of_covers": integer(basic.get("noOfCovers")),
            "is_two_stage": flag(details.get("twoStageTender")),
        },
        "work": {
            "description": stated(work.get("workDescription")),
            "product_category": category,
            "product_sub_category": stated(work.get("productSubCategory")),
            "contract_type": stated(work.get("contractType")),
            "tender_class": stated(work.get("tenderClass")),
            "location": location,
            "pincode": pincode,
            "period_of_work_days": integer(work.get("periodOfWork")),
            "bid_validity_days": integer(work.get("bidValidity")),
            "pre_qual_details": stated(work.get("preQualDetails")),
            "remarks": stated(work.get("remarks")),
            "bid_opening_place": stated(work.get("bidOpeningPlace")),
        },
        "dates": {
            "published": published,
            "document_sale_start": when(dates.get("docSaleStartDate")),
            "document_sale_end": when(dates.get("docSaleEndDate")),
            "clarification_start": when(dates.get("clarificationStartDate")),
            "clarification_end": when(dates.get("clarificationEndDate")),
            "bid_submission_start": when(dates.get("bidSubStartDate")),
            "bid_submission_end": closing,
            "bid_opening": opening,
            "financial_bid_opening": when(dates.get("finBidOpeningDate")),
            "pre_bid_meeting": when(dates.get("preBidMeetingDate"))
            or when(work.get("preBidMeetingDate")),
        },
        "fees": {
            "tender_fee": amount(fees.get("tenderFee")),
            "processing_fee": amount(fees.get("processingFee")),
            "total_tender_fee": amount(fees.get("totalTenderFee")),
            "payable_to": stated(fees.get("feePayableTo")),
            "payable_at": stated(fees.get("feePayableAt")),
            "exemption_allowed": flag(fees.get("exemptionAllowed")),
            "vat_fee": amount(fees.get("vatFee")),
            "other_fee": amount(fees.get("otherFee")),
        },
        "emd": {
            "amount": amount(emd.get("emdAmount")),
            "exemption_allowed": flag(emd.get("emdExemptionAllowed")),
            "fee_type": stated(emd.get("emdFeeType")),
            "percentage": stated(emd.get("emdPercentage")),
            "payable_to": stated(emd.get("emdPayableTo")),
            "payable_at": stated(emd.get("emdPayableAt")),
            "bank_guarantee_required": flag(emd.get("bgRequired")),
            "e_bank_guarantee_required": flag(emd.get("ebgRequired")),
        },
        "authority": {
            "officer": stated(officer.get("invitingOfficer")),
            "address": stated(officer.get("invitingOfficerAddress")),
        },
        "payment_instruments": [item for item in instruments if item],
        "covers": [
            {
                "cover_no": cover.cover_no,
                "cover_type": cover.cover_type,
                "doc_type": cover.doc_type,
                "description": cover.description,
            }
            for cover in covers
        ],
        "files": [file.as_row() for file in files],
        "corrigendums": (other.get("tenderCorrigendums") or [])[:20],
        "flags": {
            "document_download_blocked": bool(other.get("docDownBlock")),
            "alert": stated(other.get("showAlertMsg")),
        },
    }

    return DetailRead(
        work_item_id=work_item_id,
        portal_tender_id=portal_tender_id,
        reference=reference,
        title=title,
        values=values,
        content=content,
        files=files,
        covers=covers,
        notes=notes,
        raw=payload,
    )


def parse_qualification(payload: Any, *, read: DetailRead) -> dict[str, Any]:
    """The ``-view-more`` body, with "not stated" kept distinct from "not asked".

    The blocks are stored verbatim, because they are the portal's own words and
    the assessment will quote them. What is decided here is only whether the
    portal actually stated them: a tender whose qualification lives in the NIT
    has null blocks, and saying so is the honest answer.
    """

    body = payload if isinstance(payload, dict) else {}
    blocks = {name: body.get(key) for name, key in QUALIFICATION_KEYS.items()}
    stated_any = any(_has_content(value) for value in blocks.values())

    pre_qual = (read.content.get("work") or {}).get("pre_qual_details")
    defers = _refers_to_documents(pre_qual)

    if stated_any:
        reason = None
    elif defers:
        reason = (
            "The portal refers to the tender documents for qualification; "
            "it states no criteria of its own."
        )
    else:
        reason = "The portal left the qualification fields empty."

    return {
        "stated": stated_any,
        "reason": reason,
        "pre_qual_details": pre_qual,
        "refers_to_documents": defers,
        **blocks,
    }


def attach_qualification(read: DetailRead, payload: Any) -> None:
    qualification = parse_qualification(payload, read=read)
    read.qualification = qualification
    read.qualification_stated = bool(qualification["stated"])
    read.raw_qualification = payload if isinstance(payload, dict) else {}
    if not read.qualification_stated:
        read.notes.append(str(qualification["reason"]))


# --------------------------------------------------------------------------- #
# The calls
# --------------------------------------------------------------------------- #


def _refusal(response: Any, *, work_item_id: str) -> DetailRefused | None:
    if response.status_code < 400:
        return None
    body: Any = None
    try:
        body = response.json()
    except ValueError:
        body = None
    flag_text = None
    message = ""
    if isinstance(body, dict):
        flag_text = None if body.get("flag") is None else str(body.get("flag"))
        message = str(
            body.get("error") or (body.get("error-details") or {}).get("captcha") or ""
        )
    if not message:
        message = (response.text or "")[:300] or f"status {response.status_code}"
    common = {
        "status": response.status_code,
        "flag": flag_text,
        "message": message,
        "work_item_id": work_item_id,
    }
    if flag_text == "3" or "limit reached" in message.casefold():
        return DetailLimited(**common)
    return DetailRefused(**common)


def _post(
    session: PortalSession,
    path: str,
    work_item_id: str,
    *,
    captcha: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"workItemId": work_item_id}
    if captcha is not None:
        payload["captcha"] = captcha
    response = session.post(path, json=payload)
    refusal = _refusal(response, work_item_id=work_item_id)
    if refusal is not None:
        raise refusal
    try:
        body = response.json()
    except ValueError as exc:
        raise DetailUnreadable(
            f"the detail answered {response.status_code} with a body that is not JSON"
        ) from exc
    if not isinstance(body, dict):
        raise DetailUnreadable(
            f"the detail answered {response.status_code} with a "
            f"{type(body).__name__}, not an object"
        )
    return body


def read_detail(
    session: PortalSession,
    work_item_id: str,
    *,
    path: str = DETAIL_PATH,
    captcha: str | None = None,
) -> DetailRead:
    return parse_detail(
        _post(session, path, work_item_id, captcha=captcha),
        work_item_id=work_item_id,
    )


def fetch(
    session: PortalSession,
    work_item_id: str,
    *,
    detail_path: str = DETAIL_PATH,
    more_path: str = DETAIL_MORE_PATH,
    captcha: str | None = None,
) -> DetailRead:
    """Read both calls, keeping the content when the qualification fails.

    The content is the tender: work, value, place, dates, money, files. The
    qualification is a second half that a tender may legitimately have none of,
    and an unreadable or refused ``-view-more`` is recorded in ``notes`` rather
    than thrown away with the content.
    """

    read = read_detail(session, work_item_id, path=detail_path, captcha=captcha)
    try:
        payload = _post(session, more_path, work_item_id)
    except (DetailRefused, DetailUnreadable, PortalUnavailable) as exc:
        read.notes.append(
            f"The qualification call did not answer ({type(exc).__name__}); "
            "the tender content was stored without it."
        )
        return read
    attach_qualification(read, payload)
    return read
