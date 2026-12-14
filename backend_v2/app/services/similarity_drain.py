"""Drain the AI review queue in the background, one batch at a time.

The read path never calls a model. It applies whatever answer is already
stored, and a row without a current answer is shown as a possible match with
"AI check pending". This service is what turns that queue over: it finds the
rows whose answer is missing or stale, judges them in small batches, waits a
configurable floor between calls, and records how much is left.

The queue is global because the provider key is global: the same token budget
serves every company. The scheduler starts one drain at a time and the
advisory lock in :mod:`app.services.similarity_lock` keeps a manual comparison
from racing it.

The plan is computed with the same :meth:`TenderService.evaluate` the list uses,
so the review drains exactly the rows the page shows. An answer is current when
the stored ``input_hash`` matches the hash a fresh answer would be stored under.
That hash covers the confirmed capabilities, the brief, the learned digest, the
tender's content and the prompt version, so a profile edit, a re-published
notice or a new digest re-opens the row and a plain repeat read does not. The
drain uses the same hash the writer uses; it does not invent a second definition
of "stale".

An unchanged ``unsure`` is a real answer, not a missing one. Re-asking it every
cycle would spend the whole budget on the same question, so it stays pending and
waits for a profile, digest or notice change.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.db import SessionLocal
from app.core.errors import BadRequest, ServiceUnavailable
from app.core.settings import Settings, get_settings
from app.core.time import utcnow
from app.integrations.ai import requests_made
from app.models.identity import Company
from app.models.corpus import Tender
from app.repositories.work import AppStateRepository
from app.services.ai_budget import AIBudgetService
from app.services.job_types import JobCancelled
from app.services.similarity import AI_STATE_PENDING, TenderSimilarityService
from app.services.tender_service import TenderService

logger = logging.getLogger(__name__)

PROGRESS_KEY = "similarity_drain_progress"


@dataclass(slots=True)
class DrainCompany:
    company_id: uuid.UUID
    tender_ids: list[uuid.UUID]
    counts: dict[str, int] = field(default_factory=dict)


class SimilarityDrainService:
    """Find stale AI answers and judge them in bounded, spaced batches."""

    def __init__(
        self,
        session_factory: sessionmaker = SessionLocal,
        *,
        settings: Settings | None = None,
        ai=None,
    ) -> None:
        self.session_factory = session_factory
        self.settings = settings or get_settings()
        self.ai = ai

    # ---------------------------------------------------------------- plan
    def plan(self) -> list[DrainCompany]:
        """The rows that need an answer now, grouped by company.

        Only a visible row is worth a token: a rules-hidden row is Pile B and
        waits for a human, and a closed row is hidden by the deadline filter
        whatever the model would say. A tier-1/2 row is already decided by a
        whole core phrase, so it is not spent on. A current ``unsure`` is a
        settled answer and is left alone. A saved or bidding row is a human
        decision, so the model is not asked to contradict it: a fresh opinion is
        requested by the company's own "review again" action instead.
        """

        plans: list[DrainCompany] = []
        now = utcnow()
        with self.session_factory() as session:
            companies = list(
                session.scalars(
                    select(Company).where(Company.is_active.is_(True))
                ).all()
            )
            for company in companies:
                service = TenderService(session, self.settings)
                if not service.profile_complete(company):
                    # Nothing to compare against. Asking would be a wasted
                    # call and a misleading answer.
                    continue
                rows = service.tenders.list_for_company(
                    company.id,
                    closing_after=now,
                    include_dismissed=False,
                    match_patterns=service.prefilter_patterns(company),
                )
                if not rows:
                    continue
                service.evaluate(company, rows)
                pending: list[uuid.UUID] = []
                for tender, link in rows:
                    if link is not None and (link.saved_at or link.bidding_at):
                        # A save is a human decision. Spending a model call to
                        # second-guess it is waste, and the company's own
                        # "review again" button is the way to ask for a fresh
                        # opinion when one is actually wanted.
                        continue
                    verdict = service.last_verdicts.get(tender.id)
                    if verdict is None:
                        continue
                    if str(getattr(tender, "cycle_state", "active")) != "active":
                        continue
                    if verdict.get("rules_bucket") == "hidden":
                        # Pile B is judged only when a human asks for it.
                        continue
                    if int(verdict.get("rules_tier") or 7) <= 2:
                        # A whole core phrase already decided it; the AI answer
                        # could only agree or contradict a human confirmation.
                        continue
                    if verdict.get("ai_state") != AI_STATE_PENDING:
                        # kept / hidden / parked need no new call, and
                        # not_needed is already settled.
                        continue
                    if verdict.get("ai_current"):
                        # A current "unsure" is an answer, not a missing one.
                        continue
                    pending.append(tender.id)
                    if len(pending) >= self.settings.similarity_drain_scan_limit:
                        break
                if pending:
                    plans.append(
                        DrainCompany(
                            company_id=company.id,
                            tender_ids=pending,
                            counts=dict(service.last_ai_counts),
                        )
                    )
        return plans

    # ---------------------------------------------------------------- run
    def drain(
        self,
        *,
        progress: Callable[[], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        interval: float | None = None,
        max_batches: int | None = None,
        job_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Judge the planned batches, sleeping ``interval`` between calls.

        The floor is deliberately applied *between* calls, not after the last
        one: a queue of eight rows is one call and no wait, while a queue of
        160 is twenty calls paced for the provider's per-minute budget. A
        provider failure stops this invocation with the answers already stored
        kept; the caller schedules the retry.
        """

        plans = self.plan()
        total = sum(len(plan.tender_ids) for plan in plans)
        metrics: dict[str, Any] = {
            "total": total,
            "judged": 0,
            "batches": 0,
            "calls": 0,
            "yes": 0,
            "no": 0,
            "unsure": 0,
            "remaining": total,
            "companies": len(plans),
            "errors": [],
            "paused": None,
            "paused_resets_at": None,
            "retry_after": None,
        }
        if total == 0:
            self._store_progress(
                company_id=None,
                total=0,
                judged=0,
                remaining=0,
                state="idle",
                job_id=job_id,
            )
            return metrics

        size = max(self.settings.similarity_batch_size, 1)
        ceiling = (
            max_batches
            if max_batches is not None
            else self.settings.similarity_drain_max_batches
        )
        wait = (
            self.settings.similarity_drain_interval_seconds
            if interval is None
            else interval
        )
        per_company = {
            plan.company_id: {
                "total": len(plan.tender_ids),
                "judged": 0,
                "counts": plan.counts,
            }
            for plan in plans
        }

        stop = False
        for plan in plans:
            if stop:
                break
            for start in range(0, len(plan.tender_ids), size):
                if ceiling and metrics["batches"] >= ceiling:
                    stop = True
                    break
                if cancelled is not None and cancelled():
                    raise JobCancelled("The AI review was cancelled.")
                decision = self._budget_check(plan.company_id)
                if decision is not None and not decision.allowed:
                    # A pause is not an error and not a retry: the allowance is
                    # spent, and the next check is the window reset. A global
                    # pause stops the whole drain; a company pause skips that
                    # company and lets the others use what is left.
                    metrics["paused"] = decision.reason
                    metrics["paused_resets_at"] = (
                        decision.resets_at.isoformat()
                        if decision.resets_at is not None
                        else None
                    )
                    metrics["pause_status"] = decision.status
                    logger.info(
                        "AI review paused for company %s (%s)",
                        plan.company_id,
                        decision.reason,
                    )
                    if str(decision.reason or "").startswith("global"):
                        stop = True
                    break
                chunk = plan.tender_ids[start : start + size]
                run_metrics: dict[str, Any] = {}
                before = requests_made(self.ai)
                try:
                    fresh = self._judge_chunk(plan, chunk, run_metrics)
                except (BadRequest, ServiceUnavailable) as exc:
                    # The answer that is already stored is still valid. Stop
                    # here rather than spin on a rate limit; the scheduler
                    # retries after the backoff the provider asked for.
                    metrics["errors"].append(str(exc))
                    wait = getattr(exc, "retry_after", None)
                    if wait:
                        metrics["retry_after"] = float(wait)
                    self._record_budget(
                        plan.company_id, requests_made(self.ai) - before
                    )
                    stop = True
                    break
                spent = requests_made(self.ai) - before
                if spent <= 0 and fresh:
                    # A provider double has no counter (a test double, or an
                    # adapter that does not expose one). One batch is one call.
                    spent = 1
                self._record_budget(plan.company_id, spent)
                metrics["calls"] += max(int(spent), 0)
                metrics["batches"] += 1
                metrics["judged"] += fresh
                for answer in (run_metrics.get("answers") or {}).values():
                    if answer == "yes":
                        metrics["yes"] += 1
                    elif answer == "no":
                        metrics["no"] += 1
                    else:
                        metrics["unsure"] += 1
                metrics["remaining"] = max(0, total - metrics["judged"])
                company_state = per_company[plan.company_id]
                company_state["judged"] += fresh
                self._store_progress(
                    company_id=plan.company_id,
                    total=company_state["total"],
                    judged=company_state["judged"],
                    remaining=max(0, company_state["total"] - company_state["judged"]),
                    state="running",
                    job_id=job_id,
                    counts=company_state["counts"],
                )
                if wait and metrics["remaining"]:
                    self._wait(wait, progress, cancelled)

        for company_id, company_state in per_company.items():
            self._store_progress(
                company_id=company_id,
                total=company_state["total"],
                judged=company_state["judged"],
                remaining=max(0, company_state["total"] - company_state["judged"]),
                state="done" if not metrics["remaining"] else "paused",
                job_id=job_id,
                counts=company_state["counts"],
            )
        self._store_progress(
            company_id=None,
            total=total,
            judged=metrics["judged"],
            remaining=metrics["remaining"],
            state="done" if not metrics["remaining"] else "paused",
            job_id=job_id,
        )
        if metrics["judged"]:
            # The plan's counts describe what the job started with. One pass at
            # the end makes the badge describe what the answers did, without
            # making every batch pay for a recount.
            try:
                self.refresh_counts()
            except Exception:  # noqa: BLE001 - a count is not worth failing
                logger.exception("Could not refresh AI review counts")
        return metrics

    def _wait(
        self,
        seconds: float,
        progress: Callable[[], None] | None,
        cancelled: Callable[[], bool] | None,
    ) -> None:
        """Sleep in small steps so the lease is renewed and Cancel is seen."""

        remaining = float(seconds)
        while remaining > 0:
            if cancelled is not None and cancelled():
                raise JobCancelled("The AI review was cancelled.")
            if progress is not None:
                progress()
            step = min(5.0, remaining)
            time.sleep(step)
            remaining -= step

    def _judge_chunk(
        self,
        plan: DrainCompany,
        chunk: list[uuid.UUID],
        run_metrics: dict[str, Any],
    ) -> int:
        with self.session_factory() as session:
            company = session.get(Company, plan.company_id)
            if company is None:
                return 0
            tenders = [
                tender
                for tender in (session.get(Tender, tender_id) for tender_id in chunk)
                if tender is not None
            ]
            if not tenders:
                return 0
            service = TenderSimilarityService(
                session, ai=self.ai, settings=self.settings
            )
            result = service.judge_many(
                company=company,
                tenders=tenders,
                # ``None`` means "scope the digest to each notice's own decided
                # phrases"; the writer and the read path use the same function.
                digest_signature=None,
                metrics=run_metrics,
            )
            asked = set(run_metrics.get("judged_ids") or [])
            answers = {
                str(tender_id): str(payload.get("answer") or "unsure")
                for tender_id, payload in result.items()
                if str(tender_id) in asked
            }
            run_metrics["answers"] = answers
            return len(answers)

    def _budget_check(self, company_id: uuid.UUID):
        """The allowance for the next call, or ``None`` when budgets are off."""

        if not self.settings.similarity_budget_enabled:
            return None
        try:
            with self.session_factory() as session:
                service = AIBudgetService(session, settings=self.settings)
                return service.check(company_id, calls=1)
        except Exception:  # noqa: BLE001 - a budget read must not stop the drain
            logger.exception("Could not read the AI budget")
            return None

    def _record_budget(self, company_id: uuid.UUID, calls: int) -> None:
        """Record what a batch actually spent, in its own committed session."""

        if not self.settings.similarity_budget_enabled or int(calls) <= 0:
            return
        try:
            with self.session_factory() as session:
                AIBudgetService(session, settings=self.settings).record(
                    company_id, calls=int(calls), kind="drain_similarity"
                )
        except Exception:  # noqa: BLE001 - the answer is stored; the count can lag
            logger.exception("Could not record AI budget spend")

    # ------------------------------------------------------------ progress
    def refresh_counts(self) -> dict[str, dict[str, int]]:
        """Recompute each company's queue counts after a drain.

        The plan's counts are taken before the batches run, so they describe
        what the job started with. The page shows the queue after the answers
        were stored, so one pass at the end keeps the badge honest without
        making every batch pay for a full recount.
        """

        counts: dict[str, dict[str, int]] = {}
        now = utcnow()
        with self.session_factory() as session:
            companies = list(
                session.scalars(
                    select(Company).where(Company.is_active.is_(True))
                ).all()
            )
            for company in companies:
                service = TenderService(session, self.settings)
                if not service.profile_complete(company):
                    continue
                rows = service.tenders.list_for_company(
                    company.id,
                    closing_after=now,
                    include_dismissed=False,
                    match_patterns=service.prefilter_patterns(company),
                )
                service.evaluate(company, rows)
                counts[str(company.id)] = dict(service.last_ai_counts)
        for company_id, values in counts.items():
            self._store_counts(uuid.UUID(company_id), values)
        return counts

    def _store_counts(
        self, company_id: uuid.UUID, counts: dict[str, int]
    ) -> None:
        try:
            with self.session_factory() as session:
                repository = AppStateRepository(session)
                payload = dict(repository.get(PROGRESS_KEY) or {})
                key = str(company_id)
                entry = dict(payload.get(key) or {})
                entry.update(
                    {
                        "company_id": key,
                        "counts": {
                            "pending": int(counts.get("pending") or 0),
                            "unsure": int(counts.get("unsure") or 0),
                            "hidden": int(counts.get("hidden") or 0),
                            "parked": int(counts.get("parked") or 0),
                            "kept": int(counts.get("kept") or 0),
                        },
                        "updated_at": utcnow().isoformat(),
                    }
                )
                payload[key] = entry
                repository.set(PROGRESS_KEY, payload)
                session.commit()
        except Exception:  # noqa: BLE001 - progress must not fail the drain
            logger.exception("Could not store AI review counts")

    def _store_progress(
        self,
        *,
        company_id: uuid.UUID | None,
        total: int,
        judged: int,
        remaining: int,
        state: str,
        job_id: uuid.UUID | None = None,
        counts: dict[str, int] | None = None,
    ) -> None:
        """Keep a small, honest progress record the page can poll.

        It is keyed by company because the drain is global and a company's page
        must not show another company's count. A missing entry means "not
        drained in this process yet", which the UI renders as pending work.
        """

        try:
            with self.session_factory() as session:
                repository = AppStateRepository(session)
                payload = dict(repository.get(PROGRESS_KEY) or {})
                key = str(company_id) if company_id is not None else "global"
                entry = {
                    "company_id": key,
                    "job_id": str(job_id) if job_id is not None else None,
                    "total": int(total),
                    "judged": int(judged),
                    "remaining": int(remaining),
                    "state": state,
                    "updated_at": utcnow().isoformat(),
                }
                if counts:
                    entry["counts"] = {
                        "pending": int(counts.get("pending") or 0),
                        "unsure": int(counts.get("unsure") or 0),
                        "hidden": int(counts.get("hidden") or 0),
                        "parked": int(counts.get("parked") or 0),
                        "kept": int(counts.get("kept") or 0),
                    }
                payload[key] = entry
                repository.set(PROGRESS_KEY, payload)
                session.commit()
        except Exception:  # noqa: BLE001 - progress must not fail the drain
            logger.exception("Could not store AI review progress")

    def progress(self, company_id: uuid.UUID | None) -> dict[str, Any]:
        """The last recorded progress for one company (or the global queue)."""

        with self.session_factory() as session:
            payload = AppStateRepository(session).get(PROGRESS_KEY) or {}
        key = str(company_id) if company_id is not None else "global"
        return dict(payload.get(key) or {})
