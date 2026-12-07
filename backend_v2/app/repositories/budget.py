from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import case, delete, func, select
from sqlalchemy.orm import Session

from app.models.intelligence import AICallEvent


class AIBudgetRepository:
    """Provider calls as events, counted over a window.

    A counter would be smaller, but a crashed worker and a retried transaction
    can both leave a counter wrong. An event is written once and summed, so the
    budget cannot under-count work that was already paid for.
    """

    def __init__(self, session: Session) -> None:
        self.session = session

    def record(
        self,
        *,
        company_id: uuid.UUID,
        kind: str,
        calls: int,
        occurred_at: datetime,
    ) -> AICallEvent:
        row = AICallEvent(
            company_id=company_id,
            kind=kind,
            calls=max(int(calls), 0),
            occurred_at=occurred_at,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def usage(
        self,
        company_id: uuid.UUID,
        *,
        hour_start: datetime,
        day_start: datetime,
    ) -> tuple[int, int, int, int]:
        """``(company_hour, company_day, global_hour, global_day)``."""

        def _sums(*conditions) -> tuple[int, int]:
            hour = func.coalesce(
                func.sum(case((AICallEvent.occurred_at >= hour_start, AICallEvent.calls), else_=0)),
                0,
            )
            day = func.coalesce(func.sum(AICallEvent.calls), 0)
            statement = select(hour, day).where(AICallEvent.occurred_at >= day_start, *conditions)
            row = self.session.execute(statement).one()
            return int(row[0] or 0), int(row[1] or 0)

        company_hour, company_day = _sums(AICallEvent.company_id == company_id)
        global_hour, global_day = _sums()
        return company_hour, company_day, global_hour, global_day

    def prune(self, *, before: datetime, limit: int = 500) -> int:
        """Drop old events in a bounded batch.

        The budget only reads the last two days; the rest is history. A bounded
        delete keeps the recorder cheap enough to run on every call and stops
        one big cleanup from taking a lock on a busy table.
        """

        ids = list(
            self.session.scalars(
                select(AICallEvent.id)
                .where(AICallEvent.occurred_at < before)
                .limit(max(int(limit), 1))
            ).all()
        )
        if not ids:
            return 0
        result = self.session.execute(delete(AICallEvent).where(AICallEvent.id.in_(ids)))
        self.session.flush()
        return int(result.rowcount or 0)
