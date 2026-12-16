from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path

from app.core.db import SessionLocal
from app.core.errors import BadRequest, ServiceUnavailable
from app.core.settings import get_settings
from app.core.time import utcnow
from app.discovery import sessions
from app.discovery.detail_fetch import DetailFetcher
from app.discovery.intel import CorpusIntelligenceService
from app.discovery import detail as detail_api
from app.discovery import portal_mail
from app.discovery.portal import PortalSession
from app.discovery.portal_captcha import ChainedAnswerer, HumanAnswerer, PortalAnswerer
from app.discovery.sweep import FeedSweeper, FeedSweepResult
from app.discovery.browser import (
    SESSION_LOST_NOTE,
    BrowserDriverUnavailable,
    SessionLost,
    build_driver,
)
from app.discovery.documents import DocumentFetchService, enqueue_fetch
from app.discovery.service import DiscoveryService
from app.discovery.tender_extraction import (
    TERMINATION_MESSAGE,
    termination_statement,
)
from app.repositories.corpus import (
    DocumentRepository,
    TenderAuxRepository,
    TenderRepository,
)
from app.repositories.work import JobRepository
from app.services.job_events import (
    register_bidding_fetch,
    register_job_closed,
)
from app.services.job_registry import register_handler
from app.services.job_types import JobParked, JobResult
from app.services.jobs import JobService

#: A resumed job whose browser session is gone starts again from the start.
#: That is the only honest fallback: the portal binds a challenge and a file to
#: the session that opened them, so the old page cannot be reattached.
RESTARTED_NOTE = (
    "The browser session from the previous attempt was gone (the process "
    "restarted or the window was closed), so this attempt started again from "
    "the beginning."
)

logger = logging.getLogger(__name__)


def handle_sweep_portal(context) -> JobResult:
    """Read the portal's paged listing into the global corpus, page by page.

    No browser opens and no notice is clicked. The listing is a JSON POST, so a
    full pass costs one answer per five pages instead of one page per click, and
    every page is committed before the next one is asked for: stopping between
    pages loses at most the page in flight.

    The pass never opens a window. The development captcha reader answers for
    it; when the reader's answers are refused it hands the next picture to a
    person (a sweep the user started) or stops and keeps every page it stored
    (a scheduled run nobody is watching), because an unattended run that keeps
    guessing is how a client gets blocked.
    """

    settings = get_settings()
    if not settings.discovery_enabled:
        raise ServiceUnavailable("Tender discovery is not enabled in this deployment.")

    portal = portal_mail.session_for(context.job_id)
    if portal is None:
        portal = _portal(settings)
    # A challenge is bound to the session that drew it, so the session outlives
    # the park and is answered later from the app. The window is the challenge's
    # own; after it the answer could no longer be used anyway.
    portal_mail.hold(
        context.job_id,
        portal,
        ttl_seconds=settings.agent_challenge_wait_seconds,
    )

    reader = PortalAnswerer(portal, settings) if settings.captcha_ocr_enabled else None
    human = (
        HumanAnswerer(
            portal,
            settings,
            job_id=context.job_id,
            park=_parker(context, settings),
        )
        if _interactive(context)
        else None
    )
    handler = ChainedAnswerer(reader, human) if (reader or human) else None

    try:
        outcome = FeedSweeper(settings, run_id=context.run_id).sweep(
            portal=portal,
            handler=handler,
            max_pages=int(settings.sweep_max_pages or 0),
            on_step=context.heartbeat,
            on_progress=context.progress,
        )
    except JobParked:
        # The session and the picture stay held. The job is now ``needs_you``
        # and the answer arrives through the app.
        raise
    except BaseException:
        portal_mail.release(context.job_id)
        raise
    else:
        portal_mail.release(context.job_id)

    result = _feed_result(outcome)
    if outcome.stored or outcome.updated:
        # The corpus changed, so its labels and verdicts are stale, and the
        # tenders it now holds are worth a detail while they can still be bid
        # on. This is queued for *any* stop that stored something, not only a
        # finished pass: a person who cancels after 300 rows still wants the
        # full record of those 300, and a pass cut short by the meter or a
        # refusal is no different. A re-sighting that changed nothing queues
        # nothing, because the detail pass has nothing new to read either.
        _enqueue_classification(trigger="sweep")
        _enqueue_details(trigger="sweep")
    return result


def _interactive(context) -> bool:
    """Whether a person is present to answer the meter.

    A scheduled run is unattended by definition: parking it at midnight would
    hold a challenge until it expired and then retry a sweep nobody is watching.
    It reports the meter instead. A run a person started is answered in the app.
    """

    payload = context.payload or {}
    return bool(payload.get("requested_by")) or str(payload.get("trigger") or "") == "manual"


def _parker(context, settings):
    """The callback a human answerer uses to show the picture and wait."""

    def park(image: bytes, offset: int) -> None:
        image_path = _save_challenge(settings, context.job_id, image)
        context.park(
            kind="captcha",
            context={
                "kind": "portal_listing",
                # The route reads this to know the answer goes to the sweep's
                # mailbox rather than into a browser page.
                "transport": "feed",
                "offset": int(offset),
                "instructions": (
                    "The portal wants a captcha answer before it returns more of "
                    "the list. Type the characters in the picture and press "
                    "Submit: BidKaro sends your answer in the portal's own "
                    "listing request once, never stores it, and continues the "
                    "sweep from the page it stopped at."
                ),
            },
            image_path=image_path,
        )

    return park


def _feed_result(outcome: FeedSweepResult) -> JobResult:
    """A listing pass as a run report: what was read, stored and refused."""

    metrics = {
        "pages": outcome.pages,
        "rows_seen": outcome.rows_seen,
        "stored": outcome.stored,
        "updated": outcome.updated,
        "seen": outcome.seen,
        "rejected": outcome.rejected,
        "duplicates": outcome.duplicates,
        "reread_pages": outcome.reread_pages,
        "total_available": outcome.total,
        "last_offset": outcome.last_offset,
        "next_offset": outcome.next_offset,
        "resumed_from": outcome.resumed_from,
        "captchas_drawn": outcome.captchas_drawn,
        "captcha_answers": outcome.captcha_answers,
        "strikes": outcome.strikes,
        "stopped": outcome.stopped,
    }
    state = "done"
    notes: list[str] = list(outcome.notes)

    if outcome.stopped == "limited":
        state = "partial"
        notes.append(
            "The listing allowance ran out, so the pass stopped at the page it "
            "was refused on. Every page before it was stored and the next pass "
            "resumes from there."
        )
    elif outcome.stopped == "challenge":
        state = "partial"
        notes.append(
            "The portal wanted a captcha answer and none was available, so the "
            "pass stopped and kept every page it had already stored."
        )
    elif outcome.stopped == "strikes":
        state = "partial"
        notes.append(
            "The portal refused the captcha answers, so the pass stopped and "
            "kept every page it had already stored."
        )
    elif outcome.stopped == "capped":
        state = "partial"
        notes.append(
            f"The pass stopped after {metrics['pages']} page(s) because "
            "SWEEP_MAX_PAGES caps it."
        )

    if outcome.captcha_note:
        notes.append(outcome.captcha_note)
    if outcome.rejections:
        notes.append("Some rows were not listed: " + "; ".join(outcome.rejections[:5]))
    if outcome.pages == 0 and not notes:
        notes.append("The listing answered no rows.")
    notes.append(
        f"Read {outcome.pages} page(s) ({outcome.rows_seen} rows); stored "
        f"{outcome.stored} new, changed {outcome.updated} and saw "
        f"{outcome.seen} already known."
    )
    return JobResult(state=state, metrics=metrics, notes=" ".join(notes) or None)


def handle_fetch_details(context) -> JobResult:
    """Read the portal's own detail for tenders that do not have one yet.

    The detail is free and it is where the portal states the time of day, the
    fee and EMD breakdown, the inviting officer and the document list. It is
    read **once** per tender and never re-read: a changed notice arrives as a
    new ``tenderId``, so a second read would only repeat the first.

    The pass is bounded (``PORTAL_DETAIL_BATCH``) because depth is paced, not
    sprinted: a detail read costs nothing but it is still a request, and a
    tender whose deadline has passed can no longer change a decision.

    Two payloads exist because there are two callers. A sweep queues the pass
    with no ``tender_ids``, which means "the oldest open work in priority
    order". A person opening one tender's Overview queues ``tender_ids``, which
    means exactly those rows and nothing else — the same pass, aimed.
    """

    settings = get_settings()
    if not settings.discovery_enabled:
        raise ServiceUnavailable("Tender discovery is not enabled in this deployment.")

    payload = context.payload or {}
    limit = int(payload.get("limit") or settings.portal_detail_batch or 0)
    fetcher = DetailFetcher(settings, run_id=context.run_id)
    requested = payload.get("tender_ids") or []
    if requested:
        pending = fetcher.asked(list(requested))
    else:
        pending = fetcher.pending(limit=limit) if limit > 0 else []
    if not pending:
        return JobResult(
            state="done",
            metrics={"pending": 0, "stored": 0, "already": 0, "failed": 0},
            notes="Every open tender already has its detail.",
        )

    # One line at the start and one at the end. A detail pass is otherwise
    # silent — nothing per tender, no window — so without these two lines a
    # working pass and a hung one look the same in the terminal.
    logger.info(
        "Job %s: reading the detail for %d tender(s) (batch limit %d)",
        context.job_id,
        len(pending),
        limit,
    )

    stored = already = failed = 0
    files = covers = 0
    notes: list[str] = []
    failures: dict[str, int] = {}

    with _portal(settings) as portal:
        for tender_id in pending:
            # One detail per tender, so this is the point a cancel is noticed.
            context.heartbeat()
            outcome = fetcher.fetch(tender_id, portal=portal)
            if outcome.status == "stored":
                stored += 1
                files += outcome.files
                covers += outcome.covers
            elif outcome.status == "already":
                already += 1
            else:
                failed += 1
                failures[outcome.status] = failures.get(outcome.status, 0) + 1
                if outcome.note and len(notes) < 5:
                    notes.append(outcome.note)

    logger.info(
        "Job %s: detail pass finished — stored %d, already %d, failed %d "
        "(files listed %d, covers %d)",
        context.job_id,
        stored,
        already,
        failed,
        files,
        covers,
    )

    notes.insert(
        0,
        f"Read the detail for {stored} tender(s), listing {files} file(s) and "
        f"{covers} cover(s); {already} already had one.",
    )
    if failed:
        notes.insert(0, f"{failed} detail read(s) did not answer.")
    return JobResult(
        state="done" if failed == 0 else "partial",
        metrics={
            "pending": len(pending),
            "stored": stored,
            "already": already,
            "failed": failed,
            "files": files,
            "covers": covers,
            "failures": failures,
        },
        notes=" ".join(notes),
    )


def handle_classify_corpus(context) -> JobResult:
    """Refresh the corpus intelligence tables: labels, verdicts, adjudication.

    The read path stays deterministic and fast because this job has already
    done the work. Every step is idempotent, and the model only ever sees the
    ambiguous residue, in bounded batches, with ``unknown`` shown rather than
    hidden.
    """

    settings = get_settings()
    provider = None
    try:
        from app.integrations.ai import build_ai_provider

        provider = build_ai_provider(settings)
    except Exception:  # noqa: BLE001 - a missing key must not fail classification
        provider = None

    payload = context.payload or {}
    limit = int(payload.get("limit") or 500)
    with SessionLocal() as session:
        try:
            metrics = CorpusIntelligenceService(session, settings).run(
                limit=limit, provider=provider
            )
        except Exception:
            session.rollback()
            raise

    state = "done"
    notes = [
        f"Classified {metrics['classified']} tender(s) and refreshed "
        f"{metrics['verdicts']} company verdict(s)."
    ]
    if getattr(provider, "configured", False):
        notes.append(
            f"The model judged {metrics['judged']} ambiguous tender(s); "
            f"{metrics.get('no', 0)} were marked as not this company's work "
            "and demoted (never hidden), and the rest were shown."
        )
    else:
        notes.append(
            "No AI provider is configured, so ambiguous rows stay visible as "
            "possible matches."
        )
    return JobResult(state=state, metrics=metrics, notes=" ".join(notes))


def handle_fetch_documents(context) -> JobResult:
    """Fetch one tender's published documents, parking for a visible captcha.

    The fetch runs on the thread that owns the browser (``sessions``): a
    resumed job finds that thread, so the human's answer and the file it
    produced are still in the same session. If the session is gone (process
    restart, closed window) the fetch starts again honestly rather than
    pretending the old page survived.
    """

    settings = get_settings()
    if not settings.discovery_enabled:
        raise ServiceUnavailable("Document fetching is not enabled in this deployment.")

    payload = context.payload or {}
    try:
        tender_id = uuid.UUID(str(payload["tender_id"]))
    except (KeyError, ValueError) as exc:
        raise BadRequest("This fetch job does not name a tender.") from exc
    company_id = _uuid_or_none(payload.get("company_id"))
    user_id = _uuid_or_none(payload.get("user_id"))

    run = sessions.get(context.job_id)
    fresh = run is None
    restarted = fresh and _previously_parked(context)
    if fresh:
        lane = sessions.open_lane(
            context.job_id, lambda: build_driver(settings, headless=False)
        )
        try:
            run = lane.call(
                lambda driver: sessions.FetchSession(
                    job_id=context.job_id,
                    tender_id=tender_id,
                    driver=driver,
                    created_at=time.monotonic(),
                )
            )
        except BrowserDriverUnavailable as exc:
            sessions.close(context.job_id)
            raise ServiceUnavailable(str(exc)) from exc
        except Exception:
            sessions.close(context.job_id)
            raise
        sessions.put(run, lane)
    else:
        lane = run.lane or sessions.put(run)

    try:
        result = lane.call(
            lambda driver: _fetch_body(
                context,
                settings,
                run,
                fresh,
                tender_id,
                company_id,
                user_id,
            )
        )
    except SessionLost:
        sessions.close(context.job_id)
        _mark_fetch_lost(tender_id)
        return JobResult(state="partial", notes=SESSION_LOST_NOTE)
    if lane.lost:
        # A closed window is reported once, as a partial, and never retried:
        # the page it was holding cannot come back.
        sessions.close(context.job_id)
        _mark_fetch_lost(tender_id)
        return JobResult(
            state="partial", notes=SESSION_LOST_NOTE, metrics=result.metrics
        )
    return _with_note(result, RESTARTED_NOTE) if restarted else result


def _fetch_body(
    context,
    settings,
    run,
    fresh: bool,
    tender_id: uuid.UUID,
    company_id: uuid.UUID | None,
    user_id: uuid.UUID | None,
) -> JobResult:
    """The fetch itself, running on the thread that owns the browser."""

    driver = run.driver
    # Small and covered while the files are being pulled only when the
    # deployment asks for it. The default is a window a person can watch: the
    # software does not steal the screen, but it does not hide its work either.
    # A resume comes back here too, so the window returns to work mode after
    # the human's answer.
    if getattr(settings, "blur_sweep_screen", False):
        driver.begin_work()
    else:
        driver.watch()

    service = DocumentFetchService(
        SessionLocal(),
        settings=settings,
        company_id=company_id,
        actor_user_id=user_id,
    )
    try:
        if fresh:
            outcome = service.begin(run, on_step=context.heartbeat)
        else:
            outcome = service.resume(run, on_step=context.heartbeat)

        if outcome.challenge is not None:
            # The window stays minimized. The picture of the challenge and the
            # full page are shown in the app, where the answer is typed; the
            # software carries it into the portal's form once and drops it.
            image_path = _save_challenge(
                settings,
                context.job_id,
                outcome.challenge.image,
            )
            screen_path = _save_capture(
                settings, context.job_id, outcome.challenge.screenshot, "screen"
            )
            try:
                context.park(
                    kind=outcome.challenge.kind or "captcha",
                    context={
                        "tender_id": str(tender_id),
                        "document": str(
                            outcome.challenge.link.get("label")
                            or outcome.challenge.link.get("url")
                            or "document"
                        )[:200],
                        "instructions": (
                            outcome.challenge.message
                            + " Type the characters in the picture into the box "
                            "below and press Submit. BidKaro carries your answer "
                            "into the portal's form once, never stores it, and "
                            "continues the fetch in the same browser session."
                        ),
                        "screenshot_url": _capture_url(context.job_id, screen_path),
                    },
                    image_path=image_path,
                )
            except JobParked:
                raise
            except Exception:
                sessions.close(context.job_id)
                raise
    finally:
        # The parked path leaves the driver in the registry for the resume.
        service.session.close()
        if run is not None and run.pending_link is None:
            sessions.close(context.job_id)

    new_documents = [
        document_id
        for document_id in dict.fromkeys(outcome.documents)
        if document_id not in run.extracted
    ]
    run.extracted.update(new_documents)
    _enqueue_extraction(context, new_documents)

    return JobResult(
        state=outcome.state,
        metrics=outcome.metrics,
        notes=outcome.notes,
    )


def handle_refresh_tender(context) -> JobResult:
    """Re-read one known tender's detail because a person asked, and snapshot it.

    The nightly pass reads a detail once and never again. A recheck is the one
    exception, and it is the same free detail call: no browser, no captcha and
    no page walk. Two rules keep it honest:

    * the portal must answer for the tender we asked about - a different
      ``tenderId`` is a new tender, not a change to this one, and is reported
      rather than written;
    * a terminated bidding cycle is recorded only from the portal's own words
      (its status, its stage or a sentence in the detail), never inferred from a
      missing row or a passed deadline.
    """

    settings = get_settings()
    if not settings.discovery_enabled:
        raise ServiceUnavailable("Tender refresh is not enabled in this deployment.")

    payload = context.payload or {}
    try:
        tender_id = uuid.UUID(str(payload["tender_id"]))
    except (KeyError, ValueError) as exc:
        raise BadRequest("This refresh job does not name a tender.") from exc

    with SessionLocal() as session:
        tenders = TenderRepository(session)
        tender = tenders.get(tender_id)
        locator = tenders.locator(tender_id)
    if tender is None:
        return JobResult(state="partial", notes="The tender no longer exists.")
    if locator is None or not locator.portal_work_item_id:
        return JobResult(
            state="partial",
            notes=(
                "This tender has no portal work-item id, so its source cannot be "
                "rechecked. A manually uploaded tender is refreshed by uploading "
                "a newer document, and a tender read from the listing gets its id "
                "from the detail pass."
            ),
        )

    context.heartbeat()
    with _portal(settings) as portal:
        try:
            read = detail_api.fetch(
                portal,
                locator.portal_work_item_id,
                detail_path=settings.portal_detail_path,
                more_path=settings.portal_detail_more_path,
            )
        except detail_api.DetailLimited as exc:
            return JobResult(state="partial", notes=str(exc))
        except (detail_api.DetailRefused, detail_api.DetailUnreadable) as exc:
            return JobResult(state="partial", notes=str(exc))

    if (
        read.portal_tender_id
        and locator.portal_tender_id
        and read.portal_tender_id != locator.portal_tender_id
    ):
        return JobResult(
            state="partial",
            metrics={
                "tender_id": str(tender_id),
                "portal_tender_id": read.portal_tender_id,
            },
            notes=(
                "The portal answered with a different tender id, which is how it "
                "publishes a changed notice. That is a new tender: discovery will "
                "store it, and this one keeps its own record."
            ),
        )

    portal_block = (read.content or {}).get("portal") or {}
    statement = termination_statement(
        "\n".join(
            str(part)
            for part in (
                portal_block.get("status"),
                portal_block.get("stage"),
                (read.content or {}).get("work", {}).get("remarks"),
            )
            if part
        )
    )
    if statement:
        with SessionLocal() as session:
            stored = TenderRepository(session).get(tender_id)
            if stored is not None:
                TenderRepository(session).mark_terminated(
                    stored, excerpt=statement, observed_at=utcnow()
                )
                session.commit()
        return JobResult(
            state="done",
            metrics={
                "tender_id": str(tender_id),
                "cycle_state": "terminated",
                "termination_excerpt": statement,
            },
            notes=TERMINATION_MESSAGE,
        )

    with SessionLocal() as session:
        stored = TenderRepository(session).get(tender_id)
        if stored is None:
            return JobResult(state="partial", notes="The tender no longer exists.")
        outcome, notes = DiscoveryService(session, settings).refresh_detail(
            stored, read, commit=True
        )

    return JobResult(
        state="done",
        metrics={
            "tender_id": str(tender_id),
            "created": False,
            "same_tender": True,
            "outcome": outcome,
            "changed": outcome == "changed",
        },
        notes=" ".join(notes),
    )


def _save_capture(settings, job_id: uuid.UUID, image: bytes | None, prefix: str) -> str | None:
    if not image:
        return None
    base = settings.storage_dir / "captures" / str(job_id)
    base.mkdir(parents=True, exist_ok=True)
    # A new name each time, so a refreshed picture is never the old one served
    # from the browser cache.
    path = base / f"{prefix}-{uuid.uuid4().hex[:8]}.png"
    path.write_bytes(image)
    return str(path)


def _save_challenge(settings, job_id: uuid.UUID, image: bytes | None) -> str | None:
    return _save_capture(settings, job_id, image, "captcha")


def _capture_url(job_id: uuid.UUID, path: str | None) -> str | None:
    if not path:
        return None
    return f"/api/jobs/{job_id}/captures/{Path(path).name}"


def _portal(settings) -> PortalSession:
    """One portal client for a pass.

    A function rather than an inline constructor so a test can hand in a fake
    transport without a network or a browser: the client is the seam, and the
    pass itself is unchanged by it.
    """

    return PortalSession.from_settings(settings)


def _with_note(result: JobResult, note: str) -> JobResult:
    notes = " ".join(part for part in (result.notes, note) if part)
    return JobResult(state=result.state, metrics=result.metrics, notes=notes)


def _mark_fetch_lost(tender_id: uuid.UUID) -> None:
    """Record the closed window where the Documents panel reads it.

    The service writes the same note when it gets as far as finishing. This
    covers the paths that raise before that, so the panel never keeps an old,
    misleading error for a session that ended.
    """

    try:
        with SessionLocal() as session:
            documents = DocumentRepository(session).list_for_tender(
                tender_id, include_non_current=False
            )
            state = TenderAuxRepository(session).ensure_fetch_state(
                tender_id, documents_present=len(documents)
            )
            state.last_error = SESSION_LOST_NOTE
            state.last_attempt_at = utcnow()
            state.updated_at = utcnow()
            session.commit()
    except Exception:  # noqa: BLE001 - reporting must not fail the job
        pass


def _enqueue_extraction(context, document_ids: list[str]) -> None:
    if not document_ids:
        return
    from app.integrations.ai import build_ai_provider

    if not build_ai_provider().configured:
        return
    payload = context.payload or {}
    with SessionLocal() as session:
        service = JobService(session)
        for document_id in document_ids:
            service.enqueue(
                kind="extract_requirements",
                company_id=None,
                priority=60,
                payload={
                    "document_id": document_id,
                    "company_id": str(payload.get("company_id") or ""),
                    "user_id": str(payload.get("user_id") or ""),
                    "replace": False,
                },
            )


def _uuid_or_none(value) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _previously_parked(context) -> bool:
    """Whether this job had already waited for a human before this attempt."""

    latest = getattr(context, "latest_challenge", None)
    if latest is None:
        return False
    try:
        return latest() is not None
    except Exception:  # noqa: BLE001 - a lookup must not stop the job
        return False


def _enqueue_classification(*, trigger: str) -> None:
    """Queue the corpus-intelligence pass after a sweep.

    Labels and verdicts are what make the read path cheap, so they are
    refreshed as soon as the corpus has changed. The job is idempotent, so an
    extra enqueue costs a pass over already-stamped rows and nothing else.
    """

    from app.services.job_registry import get_handlers

    if "classify_corpus" not in get_handlers():
        return
    try:
        with SessionLocal() as session:
            JobService(session).enqueue(
                kind="classify_corpus",
                company_id=None,
                priority=80,
                payload={"trigger": trigger},
            )
    except Exception:  # noqa: BLE001 - a failed enqueue must not fail a sweep
        pass


def _enqueue_details(*, trigger: str) -> None:
    """Queue the detail pass after a sweep that stored or changed something.

    The queue rule is the caller's: any pass that wrote a row queues the depth
    pass, whatever stopped it, because a person who cancels after 300 tenders
    still wants those 300 read in full. A pass that merely re-saw rows it
    already held queues nothing, since there is nothing new to read.
    """

    from app.services.job_registry import get_handlers

    if "fetch_tender_details" not in get_handlers():
        return
    try:
        with SessionLocal() as session:
            # One depth pass at a time. A sweep that changed something queues
            # the next one; without this, two sweeps in a row stack two passes
            # that would each ask the portal about the same tenders.
            if JobRepository(session).has_active("fetch_tender_details"):
                return
            JobService(session).enqueue(
                kind="fetch_tender_details",
                company_id=None,
                priority=90,
                payload={"trigger": trigger},
            )
    except Exception:  # noqa: BLE001 - a failed enqueue must not fail a sweep
        pass


def start_fetch_on_bidding(
    tender_id: uuid.UUID, company_id: uuid.UUID, actor_user_id: uuid.UUID | None
) -> None:
    with SessionLocal() as session:
        enqueue_fetch(
            session,
            tender_id=tender_id,
            company_id=company_id,
            user_id=actor_user_id,
        )


def close_job_session(kind: str, job_id: uuid.UUID) -> None:
    # The listing and detail passes are plain HTTP: they hold no browser session
    # to close. The listing pass may still hold one for a parked captcha, and
    # that is released here so a cancelled sweep does not keep a live cookie.
    if kind == "sweep_portal":
        portal_mail.release(job_id)
    elif kind == "fetch_documents":
        sessions.close(job_id)


def register_discovery() -> None:
    register_handler("sweep_portal", handle_sweep_portal)
    register_handler("fetch_tender_details", handle_fetch_details)
    register_handler("classify_corpus", handle_classify_corpus)
    register_handler("fetch_documents", handle_fetch_documents)
    register_handler("refresh_tender", handle_refresh_tender)
    register_job_closed(close_job_session)
    register_bidding_fetch(start_fetch_on_bidding)
