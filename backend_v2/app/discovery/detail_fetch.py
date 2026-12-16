"""Reading one tender's detail and putting it away — once.

The detail call is unmetered, but "free" is not "free to repeat": the portal
answers the same content every time, and the corpus already keeps the first
answer. So this slice is deliberately a single fetch per tender, guarded by the
existence of a stored detail rather than by a timestamp, a hash or a schedule.
If a notice changes, the portal publishes it under a new ``tenderId``, and that
arrives as a new row from the listing sweep.

Two orderings matter and both are chosen here, not by the caller:

* **Read, then open a write transaction.** The network call does not hold a
  database connection, and a failed call writes nothing at all — a detail that
  was not read is not a detail that was read and found empty.
* **Check the tender the portal answered for.** The payload states its own
  ``tenderId``; if it disagrees with the row the work item belongs to, that is
  filed as a mismatch and nothing is stored. A detail attached to the wrong
  tender would make every later citation point at the wrong notice.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from app.core.settings import Settings
from app.core.time import utcnow
from app.discovery import detail
from app.discovery.portal import PortalSession, PortalUnavailable


def _pending_conditions(now):
    """The one definition of "still needs a detail", shared by the queue and the count.

    A tender with no work item id cannot be asked about (the portal has no handle
    for it) and a closed tender's detail can no longer change a decision, so
    neither is pending. Keeping the predicate in one place is what lets the
    number shown on the page and the work the next job does agree.
    """

    from app.models.corpus import Tender, TenderDetail, TenderLocator

    return (
        Tender.deleted_at.is_(None),
        Tender.merged_into_tender_id.is_(None),
        TenderDetail.id.is_(None),
        TenderLocator.portal_work_item_id.is_not(None),
        Tender.closing_at.is_not(None),
        Tender.closing_at >= now,
    )


@dataclass(slots=True)
class DetailFetchResult:
    """What one fetch did, in the terms a run report uses."""

    tender_id: uuid.UUID | None = None
    work_item_id: str | None = None
    #: stored | already | no_handle | missing | mismatch | limited | refused |
    #: unreadable | unavailable
    status: str = "stored"
    note: str | None = None
    notes: list[str] = field(default_factory=list)
    files: int = 0
    covers: int = 0
    qualification_stated: bool = False
    #: True when the detail was written by this call rather than found already.
    changed: bool = False

    @property
    def ok(self) -> bool:
        return self.status in {"stored", "already"}


class DetailFetcher:
    """One tender's detail: read it if it is missing, otherwise say so."""

    def __init__(self, settings: Settings, *, run_id: uuid.UUID | None = None) -> None:
        self.settings = settings
        self.run_id = run_id

    def fetch(
        self,
        tender_id: uuid.UUID,
        *,
        portal: PortalSession | None = None,
        captcha: str | None = None,
    ) -> DetailFetchResult:
        from app.core.db import SessionLocal
        from app.discovery.service import DiscoveryService
        from app.repositories.corpus import TenderDetailRepository, TenderRepository

        result = DetailFetchResult(tender_id=tender_id)

        # -- what the corpus already knows (read-only) ---------------------- #
        with SessionLocal() as session:
            tenders = TenderRepository(session)
            tender = tenders.get(tender_id)
            if tender is None:
                result.status = "missing"
                result.note = "The tender is no longer in the corpus."
                return result
            locator = tenders.locator(tender_id)
            work_item_id = locator.portal_work_item_id if locator is not None else None
            expected_tender_id = tender.portal_tender_id
            if TenderDetailRepository(session).exists(tender_id):
                result.status = "already"
                result.work_item_id = work_item_id
                result.note = "The detail was already stored; the portal was not called."
                return result

        result.work_item_id = work_item_id
        if not work_item_id:
            result.status = "no_handle"
            result.note = (
                "No work item id was kept for this tender, so the portal has no "
                "handle to answer a detail request for it. It is stored from what "
                "the listing stated."
            )
            return result

        # -- the call (no database transaction held) ------------------------ #
        opened = portal is None
        session = portal if portal is not None else PortalSession.from_settings(self.settings)
        try:
            read = detail.fetch(
                session,
                work_item_id,
                detail_path=getattr(
                    self.settings, "portal_detail_path", detail.DETAIL_PATH
                ),
                more_path=getattr(
                    self.settings, "portal_detail_more_path", detail.DETAIL_MORE_PATH
                ),
                captcha=captcha,
            )
        except detail.DetailMismatch as exc:
            result.status = "mismatch"
            result.note = str(exc)
            return result
        except detail.DetailLimited as exc:
            result.status = "limited"
            result.note = (
                f"The portal metered the detail call ({exc.message}). No second "
                "session was minted to escape it."
            )
            return result
        except detail.DetailRefused as exc:
            result.status = "refused"
            result.note = f"The portal refused the detail call: {exc.message}"
            return result
        except detail.DetailUnreadable as exc:
            result.status = "unreadable"
            result.note = str(exc)
            return result
        except PortalUnavailable as exc:
            result.status = "unavailable"
            result.note = str(exc)
            return result
        finally:
            if opened:
                session.close()

        if (
            expected_tender_id
            and read.portal_tender_id
            and expected_tender_id != read.portal_tender_id
        ):
            result.status = "mismatch"
            result.note = (
                f"The listing row is {expected_tender_id} but the detail for work "
                f"item {work_item_id} answered for {read.portal_tender_id}. Nothing "
                "was stored: a detail filed under the wrong tender would misquote "
                "it."
            )
            return result

        # -- the write ------------------------------------------------------ #
        with SessionLocal() as session:
            tenders = TenderRepository(session)
            tender = tenders.get(tender_id)
            if tender is None:
                result.status = "missing"
                result.note = "The tender left the corpus while the detail was read."
                return result
            service = DiscoveryService(session, self.settings)
            stored, notes = service.save_detail(tender, read)
            session.commit()

        result.changed = stored
        result.status = "stored" if stored else "already"
        result.notes = notes
        result.files = read.file_count
        result.covers = len(read.covers)
        result.qualification_stated = bool(read.qualification_stated)
        result.note = notes[0] if notes else None
        return result

    # -- what still needs a detail ----------------------------------------- #

    def pending(
        self,
        *,
        limit: int = 50,
    ) -> list[uuid.UUID]:
        """Tenders the corpus holds without a detail, newest first.

        A tender with no work item id is excluded: the portal has no handle for
        it, so the pass would count a request it cannot make. A closed tender is
        excluded too — its detail can no longer change a decision.
        """

        from sqlalchemy import case, exists, select

        from app.core.db import SessionLocal
        from app.models.assessment import CompanyTender
        from app.models.corpus import Tender, TenderDetail, TenderLocator
        from app.models.intelligence import CompanyTenderVerdict

        now = utcnow()
        # The pass is bounded, so the order is the priority: a tender somebody
        # saved or is bidding on first, then one the fit ladder calls a strong
        # match, then a possible one, then the rest of the open corpus. Ties are
        # newest first. ``exists`` rather than a join, because the corpus is
        # global and several companies may each have a row for the same tender.
        saved = exists().where(CompanyTender.tender_id == Tender.id)
        strong = exists().where(
            CompanyTenderVerdict.tender_id == Tender.id,
            CompanyTenderVerdict.tier <= 3,
        )
        possible = exists().where(
            CompanyTenderVerdict.tender_id == Tender.id,
            CompanyTenderVerdict.tier <= 6,
        )
        with SessionLocal() as session:
            statement = (
                select(Tender.id)
                .join(TenderLocator, TenderLocator.tender_id == Tender.id)
                .outerjoin(TenderDetail, TenderDetail.tender_id == Tender.id)
                .where(*_pending_conditions(now))
                .order_by(
                    case((saved, 0), else_=1),
                    case((strong, 0), (possible, 1), else_=2),
                    Tender.created_at.desc(),
                    Tender.id.desc(),
                )
                .limit(max(0, int(limit)))
            )
            return list(session.scalars(statement).all())

    def asked(self, tender_ids) -> list[uuid.UUID]:
        """The named tenders that still need a detail, and nothing else.

        This is the person-initiated path: they opened one tender's Overview and
        asked for its detail. It keeps the same two conditions the bulk pass
        applies — a work item handle to ask with, and no detail already stored —
        so asking twice is free and asking for a tender the portal cannot answer
        for is a clear "already has it" rather than a refusal.
        """

        from sqlalchemy import select

        from app.core.db import SessionLocal
        from app.models.corpus import Tender, TenderDetail, TenderLocator

        wanted = []
        for value in tender_ids:
            try:
                wanted.append(uuid.UUID(str(value)))
            except (TypeError, ValueError):
                continue
        if not wanted:
            return []
        with SessionLocal() as session:
            statement = (
                select(Tender.id)
                .join(TenderLocator, TenderLocator.tender_id == Tender.id)
                .outerjoin(TenderDetail, TenderDetail.tender_id == Tender.id)
                .where(
                    Tender.id.in_(wanted),
                    Tender.deleted_at.is_(None),
                    Tender.merged_into_tender_id.is_(None),
                    TenderDetail.id.is_(None),
                    TenderLocator.portal_work_item_id.is_not(None),
                )
            )
            found = set(session.scalars(statement).all())
        # Asked order, not result order: one tender means one request.
        return [tender_id for tender_id in wanted if tender_id in found]

    def coverage(self, session=None) -> dict[str, int]:
        """How many open tenders have a detail, and how many still wait for one.

        The same predicate the pass reads with, so the number on the page and the
        work the next job does can never disagree. Two counts, not a list: this
        is the health signal ("122 of 2,407"), not a queue.
        """

        from sqlalchemy import func, select

        from app.core.db import SessionLocal
        from app.models.corpus import Tender, TenderDetail, TenderLocator

        now = utcnow()
        read_statement = select(func.count()).select_from(TenderDetail)
        waiting_statement = (
            select(func.count())
            .select_from(Tender)
            .join(TenderLocator, TenderLocator.tender_id == Tender.id)
            .outerjoin(TenderDetail, TenderDetail.tender_id == Tender.id)
            .where(*_pending_conditions(now))
        )

        def read(active_session) -> dict[str, int]:
            return {
                "read": int(active_session.scalar(read_statement) or 0),
                "pending": int(active_session.scalar(waiting_statement) or 0),
            }

        if session is not None:
            return read(session)
        with SessionLocal() as own:
            return read(own)
