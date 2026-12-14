"""The AI call budget: a per-company allowance with a global guard.

A model call costs real money and the provider's quota is shared by every
company on the key. The budget is therefore two ceilings, not one:

* a **per-company** allowance (30 calls an hour, 50 a day by default), so one
  company's backlog cannot spend what the others need; and
* a **global** guard (40 an hour, 45 a day by default), because the free key's
  daily token cap is shared and the provider will refuse everyone once it is
  gone.

The effective allowance is always the smaller of the two. Both windows reset at
the top of the local hour and at local midnight. Nothing rolls over.

The budget never blocks a human's explicit action: a manual comparison still
runs, because the person asked for it. It does count those calls, so the next
background pass waits its turn.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from app.core.settings import Settings, get_settings
from app.core.time import utcnow
from app.repositories.budget import AIBudgetRepository


def _zone(name: str) -> ZoneInfo | timezone:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        # A missing tz database must not stop the product; UTC is a truthful
        # fallback and the reset time is still shown to the user.
        return timezone.utc


def _hour_window(now: datetime, tz) -> tuple[datetime, datetime]:
    local = now.astimezone(tz)
    start = local.replace(minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc), (start + timedelta(hours=1)).astimezone(
        timezone.utc
    )


def _day_window(now: datetime, tz) -> tuple[datetime, datetime]:
    local = now.astimezone(tz)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(
        timezone.utc
    )


@dataclass(slots=True)
class BudgetDecision:
    allowed: bool
    reason: str | None = None
    resets_at: datetime | None = None
    status: dict[str, Any] = field(default_factory=dict)


class AIBudgetService:
    def __init__(
        self,
        session: Session,
        *,
        settings: Settings | None = None,
    ) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.repository = AIBudgetRepository(session)

    @property
    def enabled(self) -> bool:
        return bool(self.settings.similarity_budget_enabled)

    def _windows(self, now: datetime) -> tuple[datetime, datetime, datetime, datetime]:
        tz = _zone(self.settings.similarity_budget_timezone)
        hour_start, hour_reset = _hour_window(now, tz)
        day_start, day_reset = _day_window(now, tz)
        return hour_start, hour_reset, day_start, day_reset

    def status(
        self,
        company_id: uuid.UUID,
        *,
        now: datetime | None = None,
        calls: int = 1,
    ) -> dict[str, Any]:
        """The allowance, its usage and the first window that would refuse.

        ``calls`` is the size of the request being considered. A status read
        passes 1, so "paused" means the very next call is refused.
        """

        moment = now or utcnow()
        hour_start, hour_reset, day_start, day_reset = self._windows(moment)
        company_hour, company_day, global_hour, global_day = self.repository.usage(
            company_id, hour_start=hour_start, day_start=day_start
        )
        hour_limit = int(self.settings.similarity_budget_hourly_calls)
        day_limit = int(self.settings.similarity_budget_daily_calls)
        global_hour_limit = int(self.settings.similarity_budget_global_hourly_calls)
        global_day_limit = int(self.settings.similarity_budget_global_daily_calls)

        paused: str | None = None
        reset: datetime | None = None
        if self.enabled:
            if company_hour + calls > hour_limit:
                paused, reset = "company_hourly", hour_reset
            elif company_day + calls > day_limit:
                paused, reset = "company_daily", day_reset
            elif global_hour + calls > global_hour_limit:
                paused, reset = "global_hourly", hour_reset
            elif global_day + calls > global_day_limit:
                paused, reset = "global_daily", day_reset

        return {
            "enabled": self.enabled,
            "hour_limit": hour_limit,
            "day_limit": day_limit,
            "global_hour_limit": global_hour_limit,
            "global_day_limit": global_day_limit,
            "hour_used": company_hour,
            "day_used": company_day,
            "global_hour_used": global_hour,
            "global_day_used": global_day,
            "hour_remaining": max(0, hour_limit - company_hour),
            "day_remaining": max(0, day_limit - company_day),
            "global_hour_remaining": max(0, global_hour_limit - global_hour),
            "global_day_remaining": max(0, global_day_limit - global_day),
            "hour_resets_at": hour_reset.isoformat(),
            "day_resets_at": day_reset.isoformat(),
            "paused": paused is not None,
            "paused_reason": paused,
            "resets_at": reset.isoformat() if reset is not None else None,
        }

    def check(
        self,
        company_id: uuid.UUID,
        *,
        calls: int = 1,
        now: datetime | None = None,
    ) -> BudgetDecision:
        status = self.status(company_id, now=now, calls=calls)
        return BudgetDecision(
            allowed=not status["paused"],
            reason=status["paused_reason"],
            resets_at=(
                datetime.fromisoformat(status["resets_at"])
                if status["resets_at"]
                else None
            ),
            status=status,
        )

    def record(
        self,
        company_id: uuid.UUID,
        *,
        calls: int,
        kind: str,
        now: datetime | None = None,
    ) -> None:
        """Record what was spent. Zero calls is a no-op, not a row."""

        if not self.enabled or int(calls) <= 0:
            return
        moment = now or utcnow()
        self.repository.record(
            company_id=company_id,
            kind=kind,
            calls=int(calls),
            occurred_at=moment,
        )
        retention = timedelta(
            days=max(int(self.settings.similarity_budget_retention_days), 1)
        )
        self.repository.prune(before=moment - retention)
        self.session.commit()
