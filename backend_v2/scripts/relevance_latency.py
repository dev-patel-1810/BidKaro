"""Measure the tender list read path on a real corpus.

Phase 7's promise is that the list does a bounded amount of database work no
matter how large the corpus grows: the prefilter is indexed, the rules verdict
is cached, and the AI never runs on the request path. This script prints the
timing and the exact SQL statement count of one list call so a slow page can be
told apart from a slow corpus.

Usage (from ``backend_v2``)::

    ..\\.venv\\Scripts\\python.exe scripts\\relevance_latency.py --email you@example.com
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import event  # noqa: E402

from app.core.db import SessionLocal, engine  # noqa: E402
from app.models.identity import Company
from app.repositories.identity import CompanyRepository
from app.services.tender_service import TenderService


def _company(session, *, company_id: str | None, email: str | None):
    if company_id:
        return session.get(Company, uuid.UUID(company_id))
    if email:
        return CompanyRepository(session).by_owner_email(email)
    raise SystemExit("Pass --company-id or --email.")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--company-id")
    parser.add_argument("--email")
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--sort", default="match_desc")
    args = parser.parse_args()

    with SessionLocal() as session:
        company = _company(session, company_id=args.company_id, email=args.email)
        if company is None:
            raise SystemExit("Company not found.")
        service = TenderService(session)

        # Warm the per-request caches and the connection pool. The first call
        # pays for the profile read; the page pays for the steady state.
        for _ in range(3):
            rows, total = service.list(
                company=company, sort=args.sort, limit=args.limit
            )
        print(f"company: {company.name} ({company.id})")
        print(f"visible rows: {total}")

        statements: list[str] = []

        def _record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", _record)
        try:
            timings: list[float] = []
            for _ in range(max(1, args.runs)):
                started = time.perf_counter()
                service.list(company=company, sort=args.sort, limit=args.limit)
                timings.append((time.perf_counter() - started) * 1000.0)
        finally:
            event.remove(engine, "before_cursor_execute", _record)

        timings.sort()
        print(f"runs: {len(timings)}")
        print(f"p50: {statistics.median(timings):.1f} ms")
        print(f"p95: {timings[max(0, int(len(timings) * 0.95) - 1)]:.1f} ms")
        print(f"max: {timings[-1]:.1f} ms")
        print(f"SQL statements in the measured runs: {len(statements)}")


if __name__ == "__main__":
    main()
