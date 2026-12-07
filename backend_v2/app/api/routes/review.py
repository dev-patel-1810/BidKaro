"""The internal review routes.

Every route here is absent unless ``FEATURES_REVIEW`` is on. That is the whole
point: the surface is a development tool for finding false negatives and false
positives, not a customer page. It returns 404, not 403, so a shipped build
does not advertise it.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import AuthContext, get_auth_context
from app.core.db import get_db
from app.core.errors import NotFound
from app.core.settings import get_settings
from app.services.review_service import TABS, ReviewService

router = APIRouter(prefix="/review", tags=["review"])


def _guard() -> None:
    if not get_settings().features_review:
        raise NotFound("Not found.")


class RelevantRequest(BaseModel):
    #: The phrase the notice uses and the brief is missing. Required: the
    #: action exists to name the gap, not to force a row back in.
    phrase: str = Field(min_length=1, max_length=200)


class NotRelevantRequest(BaseModel):
    phrase: str | None = Field(default=None, max_length=200)


@router.get("/status")
def review_status(
    context: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_db),
) -> dict:
    _guard()
    settings = get_settings()
    return {
        "enabled": True,
        "tabs": list(TABS),
        "company": {"id": str(context.company.id), "name": context.company.name},
        # Stated plainly so a reviewer knows the tool writes real decisions.
        "note": (
            "Internal recall review. A decision made here is kept as the "
            "company's relevance feedback and quoted in the learned note."
        ),
        "feedback_enabled": settings.feedback_enabled,
        "expiry_days": settings.feedback_expiry_days,
    }


@router.get("")
def review_list(
    tab: str = Query(default="rejected_rules"),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    context: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_db),
) -> dict:
    _guard()
    service = ReviewService(session)
    return service.list(
        context.company, tab=tab, limit=limit, offset=offset
    )


@router.get("/audit")
def review_audit(
    examples: int = Query(default=5, ge=0, le=25),
    context: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_db),
) -> dict:
    """The whole funnel over the whole corpus, computed on demand.

    This is the recall audit, kept behind the same internal flag as the rest of
    the surface. It is a read: it does not judge anything, it classifies every
    open tender to say how many rows the prefilter, the gate and the AI each
    remove, and it proves the two invariants a false negative would break.
    """

    _guard()
    from app.discovery.audit import RecallAudit

    return RecallAudit(session).run(context.company, examples=examples)


@router.post("/{tender_id}/relevant")
def review_mark_relevant(
    tender_id: uuid.UUID,
    body: RelevantRequest,
    context: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_db),
) -> dict:
    _guard()
    service = ReviewService(session)
    return service.mark_relevant(
        context.company,
        tender_id=tender_id,
        phrase=body.phrase,
        actor_user_id=context.user.id,
    )


@router.post("/{tender_id}/not-relevant")
def review_mark_not_relevant(
    tender_id: uuid.UUID,
    body: NotRelevantRequest,
    context: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_db),
) -> dict:
    _guard()
    service = ReviewService(session)
    return service.mark_not_relevant(
        context.company,
        tender_id=tender_id,
        actor_user_id=context.user.id,
        phrase=body.phrase,
    )
