"""Regenerate a company's brief (and its prose note) from the profile.

The generated summary used to be a role-list line. It is now real prose written
only from the brief's own terms, so an older generated version carries the old
text until it is regenerated. This script regenerates it deterministically and
records what changed.

It is a real write (a new brief version) unless ``--dry-run`` is given. A human
version is never overwritten: regeneration always appends a new version.

    ..\\.venv\\Scripts\\python.exe scripts\\regenerate_brief.py --company "DCS ltd"
    ..\\.venv\\Scripts\\python.exe scripts\\regenerate_brief.py --company "DCS ltd" --dry-run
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

from sqlalchemy import select  # noqa: E402

from app.core.db import SessionLocal  # noqa: E402
from app.models.identity import Company  # noqa: E402
from app.services.company_brief import CompanyBriefService  # noqa: E402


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
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    with SessionLocal() as session:
        company = _pick_company(session, args.company)
        service = CompanyBriefService(session)
        current = service.current(company.id)

        if args.dry_run:
            payload = service.derive_payload(company)
            version = None
        else:
            row = service.generate(company, commit=True)
            payload = dict(row.payload or {})
            version = row.version

        summary = str(payload.get("summary") or "")
        report = {
            "company": {"id": str(company.id), "name": company.name},
            "dry_run": bool(args.dry_run),
            "previous_version": getattr(current, "version", None),
            "previous_source_kind": getattr(current, "source_kind", None),
            "version": version,
            "counts": {
                role: len(payload.get(key) or [])
                for role, key in (
                    ("core", "core_terms"),
                    ("adjacent", "adjacent_terms"),
                    ("support", "support_terms"),
                    ("generic", "generic_terms"),
                )
            },
            "summary": summary,
            "summary_chars": len(summary),
            "summary_paragraphs": len([p for p in summary.split("\n\n") if p]),
            "role_list_shaped": summary.startswith("Core work:"),
        }

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"wrote {args.out}")

    print(f"company      {report['company']['name']}")
    print(f"version      {report['version']} (previous {report['previous_version']})")
    print(f"counts       {report['counts']}")
    print(f"summary      {report['summary_chars']} chars, {report['summary_paragraphs']} paragraphs")
    print(f"old shape    {report['role_list_shaped']}")
    print()
    print(report["summary"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
