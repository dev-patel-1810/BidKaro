"""Read-only recall audit for one company's fit gate.

This prints what the gate did to the whole corpus, not a sample: how many open
tenders there are, how many the SQL prefilter kept, how many the gate showed,
the tier spread, the verdict cache's health, the AI judgement's state, what the
brief's caps would drop, and what discovery rejected before ranking ran.

It writes nothing. Run it before and after a rule change and diff the JSON.

Run (from backend_v2, using the repository venv):

    ..\\.venv\\Scripts\\python.exe scripts\\audit_recall.py
    ..\\.venv\\Scripts\\python.exe scripts\\audit_recall.py --company "DCS ltd"
    ..\\.venv\\Scripts\\python.exe scripts\\audit_recall.py --json --out report.json

Exit code 2 means a correctness proof failed: the prefilter dropped a row the
gate would have shown, or a hidden row carries a stored AI ``yes``.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.core.db import SessionLocal  # noqa: E402
from app.discovery.audit import RecallAudit  # noqa: E402
from app.models.identity import Company  # noqa: E402


def _pick_company(session, wanted: str | None) -> Company:
    if wanted:
        company = session.scalar(
            select(Company).where(Company.name.ilike(wanted)).limit(1)
        )
        if company is None:
            try:
                import uuid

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


def _print_summary(report: dict) -> None:
    funnel = report["funnel"]
    cache = report["cache"]
    ai = report["ai"]
    prefilter = report["prefilter"]
    print(f"company            {report['company']['name']}")
    print(f"rules version      {report['rules_version']}")
    print(
        "brief              "
        f"v{report['brief']['version']} stored={report['brief']['stored']} "
        f"core={report['brief']['counts']['core']} "
        f"adjacent={report['brief']['counts']['adjacent']} "
        f"support={report['brief']['counts']['support']} "
        f"generic={report['brief']['counts']['generic']} "
        f"summary={report['brief']['summary_chars']} chars"
    )
    print()
    print(f"corpus total       {funnel['corpus_total']}")
    print(f"open               {funnel['open']}")
    print(f"prefilter kept     {funnel['prefilter_kept']}")
    print(f"prefilter dropped  {funnel['prefilter_dropped']}")
    print(f"gate visible       {funnel['gate_visible']}")
    print(f"  strong           {funnel['strong']}")
    print(f"  possible         {funnel['possible']}")
    print(f"  hidden           {funnel['hidden']}")
    print(f"visible after AI   {funnel['visible_after_ai']}")
    print(f"by tier            {funnel['by_tier']}")
    print()
    print(f"verdict cache      valid={cache['valid']} stale={cache['stale']} missing={cache['missing']}")
    print(f"ai judged          {ai['judged']} (unjudged {ai['unjudged']})")
    print(f"ai states          {ai['states']}")
    print()
    print("truncation (brief / source / dropped)")
    for role, row in report["truncation"].items():
        print(f"  {role:<16} {row['brief']} / {row['source']} / {row['dropped']}")
    print()
    print(f"discovery outcomes {report['discovery']['by_outcome']}")
    print()
    failed = False
    if prefilter["lost"]:
        failed = True
        print(f"FAIL prefilter lost {prefilter['lost']} row(s) the gate would show")
        for item in prefilter["examples"][:5]:
            print(f"   - tier {item['tier']}: {item['title'][:100]}")
    else:
        print("OK   prefilter is a superset of the gate")
    if ai["hidden_with_yes"]:
        failed = True
        print(f"FAIL {ai['hidden_with_yes']} hidden row(s) carry a stored AI yes")
        for item in ai["hidden_with_yes_examples"][:5]:
            print(f"   - {item['title'][:100]}")
    else:
        print("OK   no hidden row carries a stored AI yes")
    if failed:
        raise SystemExit(2)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--company", help="company name or id (default: the first)")
    parser.add_argument("--json", action="store_true", help="print the full JSON")
    parser.add_argument("--out", type=Path, help="write the JSON report here")
    parser.add_argument("--examples", type=int, default=10)
    args = parser.parse_args()

    with SessionLocal() as session:
        company = _pick_company(session, args.company)
        report = RecallAudit(session).run(company, examples=args.examples)

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"wrote {args.out}")
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_summary(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
