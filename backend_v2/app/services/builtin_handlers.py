from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from app.core.db import SessionLocal
from app.core.errors import BadRequest, ServiceUnavailable
from app.core.settings import get_settings
from app.core.time import utcnow
from app.integrations.ai import build_ai_provider, requests_made
from app.models.corpus import Tender
from app.models.identity import Company
from app.services.ai_budget import AIBudgetService
from app.services.company_digest import DigestService
from app.services.company_intel import CompanyDocumentIntelService
from app.services.job_registry import register_handler
from app.services.job_types import JobResult
from app.services.jobs import JobService
from app.services.requirement_service import RequirementService
from app.services.similarity import TenderSimilarityService
from app.services.similarity_drain import SimilarityDrainService
from app.services.similarity_lock import similarity_ai_lock
from app.services.workflow import WorkflowService


def handle_extract_requirements(context) -> JobResult:
    payload = context.payload or {}
    document_id = uuid.UUID(str(payload["document_id"]))
    replace = bool(payload.get("replace"))
    company_id = context.company_id
    if company_id is None and payload.get("company_id"):
        company_id = uuid.UUID(str(payload["company_id"]))
    user_id = (
        uuid.UUID(str(payload["user_id"])) if payload.get("user_id") else None
    )

    with SessionLocal() as session:
        result = RequirementService(
            session, ai=build_ai_provider()
        ).extract(
            document_id=document_id,
            replace=replace,
            company_id=company_id,
            actor_user_id=user_id,
            progress=context.heartbeat,
        )

    state = "partial" if result.stats.failed_chunks else "done"
    return JobResult(
        state=state,
        metrics=result.metrics(),
        notes=result.message,
    )


def handle_snapshot_tender(context) -> JobResult:
    payload = context.payload or {}
    tender_id = uuid.UUID(str(payload["tender_id"]))
    company_id = context.company_id
    if company_id is None and payload.get("company_id"):
        company_id = uuid.UUID(str(payload["company_id"]))
    user_id = (
        uuid.UUID(str(payload["user_id"])) if payload.get("user_id") else None
    )

    with SessionLocal() as session:
        snapshot, created, changes = WorkflowService(session).capture_snapshot(
            tender_id,
            company_id=company_id,
            actor_user_id=user_id,
        )
        return JobResult(
            state="done",
            metrics={
                "snapshot_id": str(snapshot.id),
                "created": created,
                "changes": len(changes),
            },
            notes=(
                "Captured a new tender snapshot."
                if created
                else "Nothing changed since the latest snapshot."
            ),
        )


def handle_extract_company_document(context) -> JobResult:
    payload = context.payload or {}
    document_id = uuid.UUID(str(payload["document_id"]))
    company_id = context.company_id
    if company_id is None and payload.get("company_id"):
        company_id = uuid.UUID(str(payload["company_id"]))

    with SessionLocal() as session:
        result = CompanyDocumentIntelService(
            session, ai=build_ai_provider()
        ).extract(
            document_id=document_id,
            company_id=company_id,
            progress=context.heartbeat,
        )

    state = "done" if result["state"] == "done" else "partial"
    return JobResult(
        state=state,
        metrics={
            "document_id": result["document_id"],
            "extraction_state": result["state"],
            "terms": result["terms"],
            "understanding_state": result["understanding_state"],
            "capabilities": result["capabilities"],
            "experiences": result["experiences"],
        },
        notes=result.get("error") or result.get("understanding_error"),
    )


def handle_judge_tender_similarity(context) -> JobResult:
    payload = context.payload or {}
    tender_ids = [
        uuid.UUID(str(item)) for item in (payload.get("tender_ids") or [])
    ]
    company_id = context.company_id

    with SessionLocal() as session:
        company = session.get(Company, company_id) if company_id else None
        if company is None:
            return JobResult(
                state="failed",
                notes="The company for this comparison no longer exists.",
            )
        tenders = [
            tender
            for tender in (session.get(Tender, tender_id) for tender_id in tender_ids)
            if tender is not None
        ]
        if not tenders:
            return JobResult(
                state="partial", notes="There were no tenders to compare."
            )
        try:
            settings = get_settings()
            provider = build_ai_provider(settings)
            before = requests_made(provider)
            result = TenderSimilarityService(
                session, ai=provider, settings=settings
            ).judge_many(
                company=company,
                tenders=tenders,
                # Scoped per notice: a decision about another kind of work must
                # not re-open this answer.
                digest_signature=None,
            )
            spent = requests_made(provider) - before
            if spent <= 0 and result:
                spent = 1
            # A human asked for this comparison, so the budget never blocks it.
            # It does count it, so the next background pass waits its turn.
            if spent > 0 and settings.similarity_budget_enabled:
                AIBudgetService(session, settings=settings).record(
                    company.id, calls=spent, kind="judge_tender_similarity"
                )
        except (BadRequest, ServiceUnavailable) as exc:
            return JobResult(state="partial", notes=str(exc))

    answers = [item["answer"] for item in result.values()]
    return JobResult(
        state="done",
        metrics={
            "judged": len(result),
            "yes": answers.count("yes"),
            "no": answers.count("no"),
            "unsure": answers.count("unsure"),
        },
        notes=(
            f"Compared {len(result)} tender(s) with your confirmed "
            "capabilities. These answers never decide eligibility."
        ),
    )


def handle_drain_similarity(context) -> JobResult:
    """Turn the AI review queue over in the background.

    One global limiter, one batch at a time, with a floor between provider
    calls. The job re-plans from what is still stale after every batch, so a
    restart or a cancel resumes instead of starting over. It always records the
    next check: the batch interval while work remains, the idle window once the
    queue is empty, and the backoff after a provider failure.
    """

    settings = get_settings()
    provider = build_ai_provider(settings)
    metrics: dict = {}
    if not getattr(provider, "configured", False):
        with SessionLocal() as session:
            JobService(session, settings).schedule_similarity_drain(
                when=utcnow()
                + timedelta(seconds=settings.similarity_drain_idle_seconds)
            )
        return JobResult(
            state="done",
            metrics={"skipped": True, "reason": "ai_not_configured"},
            notes="No AI key is configured, so the automatic review is paused.",
        )

    with similarity_ai_lock() as acquired:
        if not acquired:
            with SessionLocal() as session:
                JobService(session, settings).schedule_similarity_drain(
                    when=utcnow()
                    + timedelta(seconds=settings.similarity_drain_interval_seconds)
                )
            return JobResult(
                state="done",
                metrics={"skipped": True, "reason": "another_ai_job"},
                notes=(
                    "Another AI comparison is running; the review will resume "
                    "on the next check."
                ),
            )
        service = SimilarityDrainService(settings=settings, ai=provider)
        metrics = service.drain(
            progress=context.heartbeat,
            cancelled=context.cancelled,
            job_id=context.job_id,
        )

    if metrics.get("paused"):
        # The allowance is spent. The next check is the window reset, not a
        # blind retry: asking again before it resets only burns the provider's
        # refusal budget.
        delay = settings.similarity_drain_interval_seconds
        resets_at = metrics.get("paused_resets_at")
        if resets_at:
            try:
                remaining = (
                    datetime.fromisoformat(str(resets_at)) - utcnow()
                ).total_seconds()
                delay = max(delay, min(remaining, 3600.0))
            except ValueError:
                pass
        elif metrics.get("retry_after"):
            delay = min(
                float(metrics["retry_after"]),
                float(settings.similarity_drain_max_backoff_seconds),
            )
    elif metrics.get("errors"):
        delay = settings.similarity_drain_backoff_seconds
        retry_after = metrics.get("retry_after")
        if retry_after:
            delay = max(
                delay,
                min(
                    float(retry_after),
                    float(settings.similarity_drain_max_backoff_seconds),
                ),
            )
    elif metrics.get("remaining"):
        delay = settings.similarity_drain_interval_seconds
    else:
        delay = settings.similarity_drain_idle_seconds
    with SessionLocal() as session:
        JobService(session, settings).schedule_similarity_drain(
            when=utcnow() + timedelta(seconds=delay)
        )

    if metrics.get("paused"):
        state = "done"
        reason = str(metrics.get("paused") or "")
        if reason.startswith("global"):
            notes = (
                "The shared AI allowance for this window is spent, so the "
                "automatic review is paused. It resumes after the window "
                "resets; answers already stored are kept."
            )
        else:
            notes = (
                "This company's AI allowance for the current window is spent, "
                "so its automatic review is paused. It resumes after the "
                "window resets; answers already stored are kept."
            )
    elif metrics.get("errors"):
        state = "partial"
        notes = (
            "The AI review stopped on a provider error and will retry after "
            f"{int(delay)} seconds. Answers already stored are kept."
        )
    elif metrics.get("judged"):
        state = "done"
        notes = (
            f"Compared {metrics['judged']} tender(s) with the company profile. "
            "These answers never decide eligibility."
        )
    else:
        state = "done"
        notes = "The AI review queue is empty."

    return JobResult(state=state, metrics=metrics, notes=notes)


def handle_generate_company_digest(context) -> JobResult:
    """Rewrite one company's learned note when its batch is due.

    The note is written from the decisions already recorded; this handler only
    supplies the durable trigger. A failed write leaves the batch due, so the
    next scheduler tick retries instead of silently dropping what the company
    taught.
    """

    payload = context.payload or {}
    company_id = context.company_id
    if company_id is None and payload.get("company_id"):
        company_id = uuid.UUID(str(payload["company_id"]))
    if company_id is None:
        return JobResult(state="failed", notes="No company to write a note for.")

    with SessionLocal() as session:
        company = session.get(Company, company_id)
        if company is None:
            return JobResult(
                state="failed",
                notes="The company for this note no longer exists.",
            )
        service = DigestService(session)
        row = service.generate(company)
        schedule = service.schedule_out(company.id)

    return JobResult(
        state="done",
        metrics={
            "digest_id": str(row.id),
            "version": row.version,
            "counts": (row.payload or {}).get("counts") or {},
            "pending": schedule.get("pending"),
        },
        notes=(
            "Rewrote the learned note from the relevance decisions recorded "
            "since the last version."
        ),
    )


def register_builtin_handlers() -> None:
    """Handlers that belong to the base, not to the scraping module.

    Requirement extraction is part of the document base: it works on an
    uploaded PDF even when no portal module is installed. Snapshot capture is
    also base behaviour: it versions the global corpus without a browser.
    Company-profile reading is base behaviour too: it turns an uploaded
    ``about_company`` PDF into work terms, without a browser and without
    touching eligibility.
    """

    register_handler("extract_requirements", handle_extract_requirements)
    register_handler("extract_company_document", handle_extract_company_document)
    register_handler("judge_tender_similarity", handle_judge_tender_similarity)
    register_handler("drain_similarity", handle_drain_similarity)
    register_handler("generate_company_digest", handle_generate_company_digest)
    register_handler("snapshot_tender", handle_snapshot_tender)
