"""Write the learned note for one company and say what it re-opens.

The note is generated from the company's own current relevance decisions - a
save, a "not relevant" or a review verdict - and never invented. Running it is a
real write: it stores a new version of the note, exactly as
``POST /api/company/digest/generate`` does.

It prints the prose, the decision count and how many stored AI answers were
produced under a different decision set and will be re-checked.

Run (from backend_v2, using the repository venv):

    ..\\.venv\\Scripts\\python.exe scripts/generate_digest.py --company "DCS ltd"
    ..\\.venv\\Scripts\\python.exe scripts/generate_digest.py --company "DCS ltd" --out reports/digest-dcs-ltd.json

``--dry-run`` builds the note and the report without storing anything, so the
same command can preview a change.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import func, select  # noqa: E402

from app.core.db import SessionLocal  # noqa: E402
from app.models.identity import Company  # noqa: E402
from app.models.understanding import TenderSimilarityJudgment  # noqa: E402
from app.services.company_digest import DIGEST_VERSION, DigestService  # noqa: E402
from app.services.similarity import SIMILARITY_VERSION  # noqa: E402


def _pick_company(session, wanted: str | None) -> Company:
    if wanted:
        company = session.scalar(
            select(Company).where(Company.name.ilike(wanted)).limit(1)
        )
        if company is None:
            try:
                company = session.get(Company, uuid.UUID(wanted))
            except ValueError:
                company = None
        if company is None:
            raise SystemExit(f"No company matches {wanted!r}.")
        return company
    company = session.scalar(select(Company).order_by(Company.created_at.asc()))
    if company is None:
        raise SystemExit("No company exists in this database.")
    return company


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--company", help="company name or id (default: the first)")
    parser.add_argument("--out", type=Path, help="write the report JSON here")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="build the note and report without storing a version",
    )
    args = parser.parse_args()

    with SessionLocal() as session:
        company = _pick_company(session, args.company)
        service = DigestService(session)
        decisions = service.decisions(company.id)
        previous = service.current(company.id)
        previous_signature = service.current_signature(company.id)

        if args.dry_run:
            from app.services.company_digest import _prose  # noqa: PLC0415

            text = _prose(
                company.name,
                decisions,
                window_days=service.settings.feedback_expiry_days,
            )
            row = None
        else:
            row = service.generate(company, commit=True)
            text = str((row.payload or {}).get("text") or "")

        signature = service.current_signature(company.id)
        reopened = int(
            session.scalar(
                select(func.count())
                .select_from(TenderSimilarityJudgment)
                .where(
                    TenderSimilarityJudgment.company_id == company.id,
                    TenderSimilarityJudgment.prompt_version == SIMILARITY_VERSION,
                    func.coalesce(
                        TenderSimilarityJudgment.digest_signature, ""
                    )
                    != signature,
                )
            )
            or 0
        )
        report = {
            "company": {"id": str(company.id), "name": company.name},
            "dry_run": bool(args.dry_run),
            "digest_version": DIGEST_VERSION,
            "similarity_version": SIMILARITY_VERSION,
            "version": getattr(row, "version", None),
            "previous_version": getattr(previous, "version", None),
            "previous_signature": previous_signature,
            "signature": signature,
            "reopened": reopened,
            "decisions": decisions,
            "pending": service.pending(company.id),
            "feedback_enabled": service.settings.feedback_enabled,
            "expiry_days": service.settings.feedback_expiry_days,
            "text": text,
        }

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"wrote {args.out}")

    print(f"company       {report['company']['name']}")
    print(f"version       {report['version']} (previous {report['previous_version']})")
    print(f"decisions     {len(decisions)}")
    print(f"reopened      {reopened}")
    print(f"pending       {report['pending']}")
    print(f"text chars    {len(text)}")
    print()
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
