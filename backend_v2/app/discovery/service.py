"""Discovery ingestion, read-time listing and run status.

The paged feed produces plain dictionaries. This module turns each read into one
global tender row and exposes the run/status surface the frontend polls. The
feed has no directories or index pages to record: a pass reads one listing
endpoint, so "sources" means the portal or portals the corpus actually came
from, counted from the tenders themselves.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import BadRequest, ServiceUnavailable
from app.core.settings import Settings, get_settings
from app.core.time import utcnow
from app.discovery import tender_extraction as extraction
from app.models.corpus import DiscoveryCandidate, Portal, Tender
from app.models.identity import Company, User
from app.models.work import Job
from app.repositories.corpus import (
    TenderAuxRepository,
    TenderDetailRepository,
    TenderDocumentRefRepository,
    TenderRepository,
)
from app.repositories.intelligence import ObservationRepository
from app.repositories.work import RunRepository
from app.services.jobs import JobService
from app.services.workflow import WorkflowService

CPPP_CODE = "cppp"
SWEEP_KIND = "sweep_portal"
#: The depth pass that fills a listing row with the portal's own detail. It is a
#: job like any other, so the status surface can say what it last did.
DETAIL_KIND = "fetch_tender_details"
#: The run endpoints predate the feed and still exist for the page that polls
#: them. A run *is* a sweep now: there is one way to read the portal, and the
#: corpus pass is it.
RUN_KIND = SWEEP_KIND
CLASSIFY_KIND = "classify_corpus"
_SAFE_ID = re.compile(r"[^a-z0-9]+")


def _norm(value: str | None) -> str:
    return _SAFE_ID.sub("", (value or "").casefold())


def _noon(value: date) -> datetime:
    return datetime.combine(value, time(12, 0), tzinfo=timezone.utc)


def _first_date(value: str | None) -> date | None:
    if not value:
        return None
    direct = extraction.parse_date_token(value)
    if direct is not None:
        return direct
    for match in re.finditer(
        r"\d{1,2}[-/.\s][A-Za-z0-9]{2,9}[-/.\s]\d{2,4}"
        r"|\d{1,2}[-/]\d{1,2}[-/]\d{2,4}",
        value,
    ):
        parsed = extraction.parse_date_token(match.group(0))
        if parsed is not None:
            return parsed
    return None


def _closing_date(value: str | None, *, today: date) -> date | None:
    if not value:
        return None
    facts = extraction.read_close_date(value, today=today)
    if facts.deadline is not None:
        return facts.deadline
    return _first_date(value)


def _amount(value: str | None) -> Decimal | None:
    if not value:
        return None
    match = re.search(r"\d[\d,]*(?:\.\d+)?", value)
    if not match:
        return None
    try:
        amount = Decimal(match.group(0).replace(",", ""))
    except InvalidOperation:
        return None
    return amount if amount > 0 else None


def _json_safe(value: Any) -> Any:
    """A mapped payload as JSONB can hold it.

    The parse keeps real instants and decimals so the columns beside it are
    typed; the stored evidence is JSON, where an instant is an ISO string and a
    decimal is its exact digits. Nothing is rounded and nothing is dropped.
    """

    if value is None:
        return None
    return json.loads(json.dumps(value, default=str))


def dedupe_key_for(
    *,
    portal_code: str,
    portal_tender_id: str | None,
    reference: str | None,
    work_title: str | None,
    organisation: str | None,
) -> str:
    """The deterministic fallback identity, with no dates in it."""

    if portal_tender_id:
        base = f"portal:{portal_code}:{_norm(portal_tender_id)}"
    else:
        base = "|".join(
            part
            for part in (
                portal_code,
                _norm(reference),
                _norm(work_title),
                _norm(organisation),
            )
            if part
        )
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class IngestResult:
    """What one read of one notice produced.

    ``created`` is a row the corpus did not have; ``changed`` names the content
    fields that moved on a row it did have; both empty means the same tender was
    read again and says the same thing. Nothing here is a judgement about the
    tender — only what the write actually did.
    """

    tender: Tender | None
    created: bool
    changed: tuple[str, ...]
    reason: str | None

    @property
    def seen(self) -> bool:
        return self.tender is not None and not self.created and not self.changed


class DiscoveryService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.tenders = TenderRepository(session)
        self.runs = RunRepository(session)
        self.jobs = JobService(session, self.settings)

    # -- status / runs ----------------------------------------------------

    def _portal(self) -> Portal:
        portal = self.session.scalar(select(Portal).where(Portal.code == CPPP_CODE))
        base_url = getattr(self.settings, "portal_base_url", None)
        if portal is None:
            portal = Portal(
                code=CPPP_CODE,
                name="Central Public Procurement Portal",
                base_url=base_url or "https://etenders.gov.in",
            )
            self.session.add(portal)
            self.session.flush()
        elif base_url and portal.base_url != base_url:
            # The portal moved from the old JSP host to GePNIC 2.x; the code
            # stays (it is part of the dedupe key of every stored row) but the
            # address people click must be the one we actually read.
            portal.base_url = base_url
        return portal

    def status(self) -> dict[str, Any]:
        last_run = self.session.scalar(
            select(Job)
            .where(Job.kind == RUN_KIND)
            .order_by(Job.created_at.desc())
            .limit(1)
        )
        last_completed = self.jobs.last_completed_run_at()
        scraper_due = self.jobs.scheduler_due()
        tender_count = int(
            self.session.scalar(
                select(func.count(Tender.id)).where(Tender.deleted_at.is_(None))
            )
            or 0
        )
        source_count = int(
            self.session.scalar(
                select(func.count(func.distinct(Tender.portal_id))).where(
                    Tender.deleted_at.is_(None)
                )
            )
            or 0
        )
        return {
            "enabled": self.settings.discovery_enabled,
            "last_run": last_run,
            "last_completed_run_at": last_completed,
            "due": scraper_due,
            "tender_count": tender_count,
            "source_count": source_count,
            "sweep": self.sweep_status(),
            "caps": {
                # A pass is measured in listing pages now: one captcha buys a
                # fixed number of calls and a page is the portal's own maximum
                # of seventy rows, so a page is the honest unit.
                "page_size": self.settings.portal_page_size,
                "max_pages": self.settings.sweep_max_pages,
                "interval_hours": self.settings.scrape_interval_hours,
            },
        }

    def list_sources(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """The portals the corpus came from, newest read first.

        The feed reads a listing endpoint rather than walking a directory of
        index pages, so a source here is a portal with stored tenders, not a
        page: ``seen_count`` is how many notices it gave the corpus and
        ``last_seen_at`` is the most recent read of any of them.
        """

        rows = self.session.execute(
            select(
                Portal.code,
                Portal.name,
                Portal.base_url,
                func.max(Tender.updated_at),
                func.count(Tender.id),
            )
            .join(Tender, Tender.portal_id == Portal.id)
            .where(Tender.deleted_at.is_(None))
            .group_by(Portal.id, Portal.code, Portal.name, Portal.base_url)
            .order_by(func.count(Tender.id).desc())
            .limit(limit)
        ).all()
        return [
            {
                "url": row[2] or row[0],
                "name": row[1],
                "last_seen_at": row[3],
                "seen_count": row[4],
                "reason": None,
            }
            for row in rows
        ]

    def list_runs(
        self, company_id: uuid.UUID, *, limit: int = 50
    ) -> list[Job]:
        return self.jobs.list_visible(
            company_id, kind=RUN_KIND, limit=limit
        )

    def get_run(self, job_id: uuid.UUID, company_id: uuid.UUID) -> Job:
        job = self.jobs.get_visible(job_id, company_id)
        if job.kind != RUN_KIND:
            raise BadRequest("That job is not a discovery run.")
        return job

    def cancel_run(self, job_id: uuid.UUID, company_id: uuid.UUID) -> Job:
        job = self.get_run(job_id, company_id)
        return self.jobs.cancel(job.id, company_id)

    # -- sweeps -----------------------------------------------------------

    def list_sweeps(
        self, company_id: uuid.UUID, *, limit: int = 20
    ) -> list[Job]:
        return self.jobs.list_visible(company_id, kind=SWEEP_KIND, limit=limit)

    def get_sweep(self, job_id: uuid.UUID, company_id: uuid.UUID) -> Job:
        job = self.jobs.get_visible(job_id, company_id)
        if job.kind != SWEEP_KIND:
            raise BadRequest("That job is not a portal sweep.")
        return job

    def cancel_sweep(self, job_id: uuid.UUID, company_id: uuid.UUID) -> Job:
        """Ask a sweep to stop at the next page boundary.

        The worker checks the row on every step, so the sweep stops before it
        reads another page. Everything already stored stays stored: a
        cancelled sweep is progress, not a rollback.
        """

        job = self.get_sweep(job_id, company_id)
        return self.jobs.cancel(job.id, company_id)

    def start_sweep(
        self, *, company: Company, user: User
    ) -> tuple[Job, bool]:
        if not self.settings.discovery_enabled:
            raise ServiceUnavailable(
                "Tender discovery is not installed in this deployment."
            )
        active = self.jobs.list_visible(
            company.id,
            states=["queued", "running", "needs_you"],
            kind=SWEEP_KIND,
            limit=1,
        )
        if active:
            return active[0], False
        job, created = self.jobs.enqueue(
            kind=SWEEP_KIND,
            company_id=company.id,
            lane="browser",
            # Below an interactive run: the sweep is a background chore and
            # must not delay work the user is watching.
            priority=30,
            payload={"requested_by": str(user.id), "trigger": "manual"},
        )
        return job, created

    def sweep_status(self) -> dict[str, Any]:
        last = self.session.scalar(
            select(Job)
            .where(Job.kind == SWEEP_KIND)
            .order_by(Job.created_at.desc())
            .limit(1)
        )
        summary = None
        if last is not None:
            # A sweep returns counts, not just a state. The last read is what
            # the page shows, so "swept at 2am, 41 pages, 312 rows, 96 stored"
            # is visible without opening a log.
            latest = self.runs.list_for_job(last.id)
            run = latest[0] if latest else None
            if run is not None:
                summary = {
                    "state": run.status,
                    "metrics": run.metrics or {},
                    "notes": run.notes,
                    "finished_at": run.finished_at,
                }
        return {
            "last_sweep": last,
            "last_summary": summary,
            "details": self.detail_status(),
            "due": self.jobs.scheduler_due(),
            "caps": {
                # The feed is a paged POST, so the caps are pages, not
                # organisations: one captcha buys a fixed number of calls, and a
                # page is the server's own maximum of 70 rows.
                "page_size": self.settings.portal_page_size,
                "max_pages": self.settings.sweep_max_pages,
                "interval_hours": self.settings.scrape_interval_hours,
            },
        }

    def detail_status(self) -> dict[str, Any]:
        """How much of the corpus has its detail, and what the last pass did.

        A sweep stores listing rows; the detail pass fills them in. Without this
        the page can say "312 tenders" and never say that 2,285 of them still
        have no detail — which is the only number that tells you whether the
        depth pass is working at all.
        """

        from app.discovery.detail_fetch import DetailFetcher

        coverage = DetailFetcher(self.settings).coverage(self.session)
        last = self.session.scalar(
            select(Job)
            .where(Job.kind == DETAIL_KIND)
            .order_by(Job.created_at.desc())
            .limit(1)
        )
        run = None
        if last is not None:
            latest = self.runs.list_for_job(last.id)
            run = latest[0] if latest else None
        return {
            "read": coverage["read"],
            "pending": coverage["pending"],
            "last_run": (
                {
                    "job_id": last.id,
                    "state": run.status if run is not None else last.state,
                    "metrics": (run.metrics or {}) if run is not None else {},
                    "notes": run.notes if run is not None else last.last_error,
                    "started_at": run.started_at if run is not None else None,
                    "finished_at": run.finished_at if run is not None else None,
                }
                if last is not None
                else None
            ),
        }

    # -- corpus intelligence ----------------------------------------------

    def start_classification(self, *, user: User) -> tuple[Job, bool]:
        """Queue the labelling and verdict pass.

        It is safe to ask for this at any time: every step is idempotent, and
        a row that is already stamped is skipped. A second request while one
        is queued returns the queued job rather than stacking duplicates.
        """

        if not self.settings.discovery_enabled:
            raise ServiceUnavailable(
                "Tender discovery is not installed in this deployment."
            )
        active = self.jobs.list_visible(
            None,
            states=["queued", "running"],
            kind=CLASSIFY_KIND,
            limit=1,
        )
        if active:
            return active[0], False
        return self.jobs.enqueue(
            kind=CLASSIFY_KIND,
            company_id=None,
            priority=70,
            payload={"requested_by": str(user.id), "trigger": "manual"},
        )

    def classification_status(self) -> dict[str, Any]:
        last = self.session.scalar(
            select(Job)
            .where(Job.kind == CLASSIFY_KIND)
            .order_by(Job.created_at.desc())
            .limit(1)
        )
        return {
            "last_classification": last,
            "batch_size": self.settings.classification_batch_size,
            "max_batches": self.settings.classification_max_batches,
        }

    def start_run(
        self, *, company: Company, user: User
    ) -> tuple[Job, bool]:
        """Queue a discovery pass.

        This is the same job as :meth:`start_sweep`. It used to be a
        profile-first browser walk; the portal's feed is now the only way to
        read the list, so a second code path would only disagree with the first
        about what is on the portal. The name and its endpoint stay because the
        page polls them.
        """

        return self.start_sweep(company=company, user=user)

    # -- ingestion --------------------------------------------------------

    def record_candidate(
        self,
        *,
        run_id: uuid.UUID | None,
        url: str,
        kind: str,
        outcome: str,
        reason: str | None = None,
        listing_url: str | None = None,
    ) -> None:
        if run_id is None or not url:
            return
        existing = self.session.scalar(
            select(DiscoveryCandidate).where(
                DiscoveryCandidate.run_id == run_id,
                DiscoveryCandidate.url == url,
                DiscoveryCandidate.kind == kind,
            )
        )
        now = utcnow()
        if existing is None:
            self.session.add(
                DiscoveryCandidate(
                    run_id=run_id,
                    url=url[:4000],
                    kind=kind,
                    outcome=outcome,
                    reason=(reason or None) and reason[:1000],
                    listing_url=(listing_url or None) and listing_url[:4000],
                    first_seen_at=now,
                    last_seen_at=now,
                )
            )
        else:
            existing.outcome = outcome
            existing.reason = (reason or None) and reason[:1000]
            existing.listing_url = (listing_url or None) and listing_url[:4000]
            existing.last_seen_at = now
        self.session.flush()

    def _values_for_notice(
        self,
        notice: dict[str, Any],
        portal: Portal,
        *,
        extracted_from: str = "notice_page",
    ) -> tuple[dict[str, Any] | None, str | None]:
        today = utcnow().date()
        title = extraction.normalize_text(notice.get("title") or "")
        if not title or extraction.is_listing_page(title):
            return None, "The page was a category or index, not one work."
        page_text = notice.get("page_text") or ""
        if extracted_from != "listing_table" and extraction.is_error_page(page_text):
            return None, "The page was an error page."

        tender_id = extraction.normalize_tender_id(notice.get("tender_id"))
        reference = extraction.normalize_text(notice.get("reference_number") or "")
        closing = _closing_date(notice.get("closing_date"), today=today)
        if closing is None:
            return None, "No closing date could be read."
        if closing < today:
            return None, "The closing date is in the past."
        published = _first_date(notice.get("publishing_date"))

        authority = extraction.normalize_text(notice.get("authority") or "") or None
        organisation = (
            extraction.normalize_text(notice.get("organisation_chain") or "") or None
        )
        location = extraction.normalize_text(notice.get("location") or "") or None
        value = _amount(notice.get("value"))

        dedupe_key = dedupe_key_for(
            portal_code=portal.code,
            portal_tender_id=tender_id,
            reference=reference,
            work_title=title,
            organisation=organisation or authority,
        )
        raw = {
            "notice": {
                key: notice.get(key)
                for key in (
                    "tender_id",
                    "work_item_id",
                    "reference_number",
                    "closing_date",
                    "publishing_date",
                    "opening_date",
                    "location",
                    "value",
                    "bid_validity",
                )
            },
            "evidence": notice.get("extracted_evidence") or {},
            "document_links": (notice.get("document_links") or [])[:50],
            "page_text_sha256": hashlib.sha256(
                page_text.encode("utf-8")
            ).hexdigest(),
            "page_text_excerpt": page_text[:20_000],
        }
        content_hash = hashlib.sha256(
            json.dumps(
                {
                    "title": title,
                    "reference": reference,
                    "closing": closing.isoformat(),
                    "published": published.isoformat() if published else None,
                    "value": str(value) if value is not None else None,
                    "location": location,
                    "organisation": organisation,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        values = {
            "portal_id": portal.id,
            "portal_tender_id": tender_id,
            "reference": reference or None,
            "reference_normalised": _norm(reference) or None,
            "authority": authority,
            "organisation_chain": organisation,
            "work_title": title[:400],
            "work_type": None,
            "location": location,
            "region": location,
            "closing_at": _noon(closing),
            "published_at": _noon(published) if published else None,
            "value_amount": value,
            "currency": "INR",
            "source_type": "official_portal",
            "extracted_from": extracted_from,
            "source_url": (notice.get("notice_url") or "")[:4000] or None,
            "retrieved_at": utcnow(),
            "content_hash": content_hash,
            "unverified": (None if extracted_from == "listing_table" else []),
            "raw": raw,
        }
        return values, None

    def _observe(
        self,
        notice: dict[str, Any],
        *,
        outcome: str,
        tender_id: uuid.UUID | None = None,
        run_id: uuid.UUID | None = None,
        reason: str | None = None,
    ) -> None:
        """Write one sighting to the audit trail.

        This is a record of what the run actually saw, so it is written from
        the notice as read: the organisation it was found under, the row's
        tender id and reference, and the address. The address is kept as
        evidence but the route key is built from the durable fields, because a
        portal notice address stops working when the session ends.
        """

        organisation = extraction.normalize_text(
            notice.get("authority")
            or notice.get("organisation_chain")
            or notice.get("organisation")
            or ""
        )
        portal_tender_id = extraction.normalize_tender_id(notice.get("tender_id"))
        reference = extraction.normalize_text(notice.get("reference_number") or "")
        title = extraction.normalize_text(notice.get("title") or "")
        route_key = " | ".join(
            part
            for part in (organisation, portal_tender_id or reference or title)
            if part
        )
        ObservationRepository(self.session).record(
            route_key=route_key or title or "unknown",
            outcome=outcome,
            tender_id=tender_id,
            run_id=run_id,
            organisation=organisation or None,
            listing_url=notice.get("listing_url"),
            portal_tender_id=portal_tender_id,
            reference=reference or None,
            href=notice.get("notice_url"),
            reason=reason,
        )

    def ingest_notice(
        self,
        notice: dict[str, Any],
        *,
        run_id: uuid.UUID | None = None,
        today: date | None = None,
        extracted_from: str = "notice_page",
    ) -> tuple[Tender | None, bool, str | None]:
        """Store one notice and say whether it was new, changed or a re-sighting."""

        result = self.ingest_notice_detailed(
            notice, run_id=run_id, today=today, extracted_from=extracted_from
        )
        return result.tender, result.created, result.reason

    def ingest_notice_detailed(
        self,
        notice: dict[str, Any],
        *,
        run_id: uuid.UUID | None = None,
        today: date | None = None,
        extracted_from: str = "notice_page",
    ) -> IngestResult:
        """The full answer of one read: the row, whether it is new, what moved.

        ``changed`` is empty for a row the corpus already holds with the same
        content, which is the common case on a nightly re-read. The sweep counts
        that as *seen*, not as an update, so "updated 70" can never mean "read
        the same page twice".
        """

        portal = self._portal()
        values, reason = self._values_for_notice(
            notice, portal, extracted_from=extracted_from
        )
        if values is None:
            self.record_candidate(
                run_id=run_id,
                url=str(notice.get("notice_url") or notice.get("title") or "unknown"),
                kind="tender_candidate",
                outcome="rejected",
                reason=reason,
                listing_url=notice.get("listing_url"),
            )
            self._observe(notice, outcome="rejected", run_id=run_id, reason=reason)
            self.session.commit()
            return IngestResult(None, False, (), reason)

        dedupe_key = str(
            dedupe_key_for(
                portal_code=portal.code,
                portal_tender_id=values.get("portal_tender_id"),
                reference=values.get("reference"),
                work_title=values.get("work_title"),
                organisation=values.get("organisation_chain")
                or values.get("authority"),
            )
        )
        try:
            tender, created, changed = self.tenders.upsert(
                values, dedupe_key=dedupe_key
            )
            locator_values = {
                "portal_id": portal.id,
                "portal_tender_id": values.get("portal_tender_id"),
                "reference": values.get("reference"),
                "organisation_chain": values.get("organisation_chain"),
                "work_title": values.get("work_title"),
                "published_on": (
                    values["published_at"].date()
                    if values.get("published_at") is not None
                    else None
                ),
                "last_verified_at": utcnow(),
            }
            # The row's opaque handle is how the detail call asks about this
            # tender. It is refreshed on every sighting and never sent as None:
            # a read without a handle must not wipe the one already stored.
            work_item_id = (
                extraction.normalize_text(str(notice.get("work_item_id") or "")) or None
            )
            if work_item_id:
                locator_values["portal_work_item_id"] = work_item_id
            self.tenders.upsert_locator(tender.id, locator_values)
            if created or changed:
                # A corrigendum is only ever a proposal; a human confirms or
                # rejects it later. A re-sighting with nothing new is not a
                # second version, so it does not spend a snapshot on itself.
                WorkflowService(self.session).propose_lineage(
                    tender.id,
                    company_id=None,
                    actor_user_id=None,
                    commit=False,
                )
                WorkflowService(self.session).capture_snapshot(
                    tender.id,
                    company_id=None,
                    actor_user_id=None,
                    commit=False,
                )
            outcome = "stored" if created else ("updated" if changed else "seen")
            self.record_candidate(
                run_id=run_id,
                url=str(notice.get("notice_url") or dedupe_key),
                kind="tender_candidate",
                outcome=outcome,
                reason=None,
                listing_url=notice.get("listing_url"),
            )
            self._observe(
                notice,
                outcome=outcome,
                tender_id=tender.id,
                run_id=run_id,
            )
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise
        return IngestResult(tender, created, changed, None)

    def save_detail(
        self,
        tender: Tender,
        read: Any,
        *,
        commit: bool = False,
    ) -> tuple[bool, list[str]]:
        """Store one detail read, once per tender.

        The detail is the portal's own structured statement about a tender, so
        it is a *fuller* read than the listing row: a field it states replaces
        what the row said, a field it leaves blank leaves the row's value alone,
        and nothing is emptied. It is read once — a second call would repeat the
        same content, and the portal publishes a changed notice under a new
        ``tenderId`` rather than editing this one.

        Returns ``(stored, notes)``. ``stored`` is false when a detail already
        existed, which is the caller's signal that the portal does not need
        asking again.
        """

        details = TenderDetailRepository(self.session)
        if details.exists(tender.id):
            return False, [
                "This tender already has its detail; it is read once and "
                "never fetched again."
            ]

        try:
            # A savepoint, because two passes can read the same tender at the
            # same moment: a sweep's batch and a person's "Read detail" button
            # overlap exactly on the tender somebody just opened. The unique
            # constraint on ``tender_details.tender_id`` decides between them;
            # the loser rolls back to here and reports the same "already" the
            # database now says, instead of failing a job over a race.
            with self.session.begin_nested():
                notes = self._write_detail(tender, read)
        except IntegrityError:
            return False, [
                "Another read of this tender's detail landed first; it is read "
                "once and never fetched again."
            ]
        if commit:
            self.session.commit()
        return True, notes

    def refresh_detail(
        self,
        tender: Tender,
        read: Any,
        *,
        commit: bool = False,
    ) -> tuple[str, list[str]]:
        """Re-read one tender's detail because a human asked, not because a pass did.

        The nightly pass reads a detail once and never again; a *recheck* is the
        one case where a second read is the point. The portal publishes a change
        as a new ``tenderId``, so the two honest outcomes are:

        * the same tender id, the same content — nothing changed, and the
          locator records that the source was verified now;
        * the same tender id, different content — the detail row is updated, the
          fields the portal states are applied, and a snapshot is captured so
          the change is reviewable.

        A different tender id is not a change to this tender: it is a new tender,
        and the sweep will store it. Nothing is written for it here.

        Returns ``(outcome, notes)`` where outcome is ``unchanged``, ``changed``
        or ``stored``.
        """

        notes = list(read.notes)
        details = TenderDetailRepository(self.session)
        existing = details.get(tender.id)
        if existing is None:
            notes = self._write_detail(tender, read)
            if commit:
                self.session.commit()
            return "stored", notes

        digest = hashlib.sha256(
            json.dumps(_json_safe(read.raw), sort_keys=True).encode("utf-8")
        ).hexdigest()
        if digest == existing.content_sha256:
            self.tenders.upsert_locator(
                tender.id,
                {
                    "portal_work_item_id": read.work_item_id,
                    "portal_tender_id": tender.portal_tender_id,
                    "last_verified_at": utcnow(),
                },
            )
            if commit:
                self.session.commit()
            notes.append(
                "The portal states the same detail as the stored read; nothing "
                "changed."
            )
            return "unchanged", notes

        existing.content = _json_safe(read.content)
        existing.qualification = _json_safe(read.qualification)
        existing.qualification_stated = bool(read.qualification_stated)
        existing.raw_content = _json_safe(read.raw)
        existing.raw_qualification = _json_safe(read.raw_qualification)
        existing.content_sha256 = digest
        existing.fetched_at = utcnow()

        for field, value in read.values.items():
            if value is None:
                continue
            setattr(tender, field, value)
        tender.updated_at = utcnow()

        self.tenders.upsert_locator(
            tender.id,
            {
                "portal_work_item_id": read.work_item_id,
                "portal_tender_id": tender.portal_tender_id,
                "last_verified_at": utcnow(),
            },
        )
        TenderDocumentRefRepository(self.session).replace_for_tender(
            tender.id, [file.as_row() for file in read.files]
        )
        if read.covers:
            TenderAuxRepository(self.session).replace_covers(
                tender.id, "v1", [cover.as_row() for cover in read.covers]
            )
        WorkflowService(self.session).capture_snapshot(
            tender.id,
            company_id=None,
            actor_user_id=None,
            commit=False,
        )
        notes.append("The portal states a different detail; the tender was updated.")
        if commit:
            self.session.commit()
        return "changed", notes

    def _write_detail(self, tender: Tender, read: Any) -> list[str]:
        """Write one detail read onto the tender and its related rows."""

        notes = list(read.notes)
        TenderDetailRepository(self.session).add(
            {
                "tender_id": tender.id,
                "work_item_id": read.work_item_id,
                "portal_tender_id": read.portal_tender_id,
                "content": _json_safe(read.content),
                "qualification": _json_safe(read.qualification),
                "qualification_stated": bool(read.qualification_stated),
                "raw_content": _json_safe(read.raw),
                "raw_qualification": _json_safe(read.raw_qualification),
                "content_sha256": hashlib.sha256(
                    json.dumps(_json_safe(read.raw), sort_keys=True).encode("utf-8")
                ).hexdigest(),
                "fetched_at": utcnow(),
            }
        )

        for field, value in read.values.items():
            if value is None:
                continue
            setattr(tender, field, value)
        # The detail outranks a listing row, so a later sweep may not downgrade
        # the provenance of what is now a structured portal read.
        tender.extracted_from = "tender_detail"
        tender.updated_at = utcnow()

        self.tenders.upsert_locator(
            tender.id,
            {
                "portal_work_item_id": read.work_item_id,
                "portal_tender_id": tender.portal_tender_id,
                "last_verified_at": utcnow(),
            },
        )
        TenderDocumentRefRepository(self.session).replace_for_tender(
            tender.id, [file.as_row() for file in read.files]
        )
        if read.covers:
            # The portal's own cover table is the expected-document list the
            # checklist and the readiness score read.
            TenderAuxRepository(self.session).replace_covers(
                tender.id, "v1", [cover.as_row() for cover in read.covers]
            )

        WorkflowService(self.session).capture_snapshot(
            tender.id,
            company_id=None,
            actor_user_id=None,
            commit=False,
        )
        notes.append(
            f"Stored the portal's detail: {len(read.files)} file(s) listed, "
            f"{len(read.covers)} cover(s)."
        )
        if not read.qualification_stated:
            notes.append(
                "The portal stated no qualification criteria for this tender."
            )
        return notes
