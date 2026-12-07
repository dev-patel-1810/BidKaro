"""What discovery saw, and how much of it reached the corpus.

The candidate table is append-only: every run writes one row per URL it read,
including the ones it rejected. That makes a coverage audit possible without
guessing:

* how many distinct URLs were seen, and how many are notices (``tender_candidate``)
  rather than directory/list pages (``source``);
* how many distinct notice URLs were stored, rejected or unreadable;
* which tenders in the corpus have no candidate row at all (a coverage gap);
* which ``stored`` candidates map to no live tender (an ingestion gap);
* the rejection reasons, grouped, with samples.

A URL may be rejected in one run and stored in another: the work-type rule is
run- and profile-specific. Those URLs are counted as ``conflicting`` and are not
an error, but a notice rejected for every profile is worth reading.

Read-only. Run from backend_v2:

    ..\\.venv\\Scripts\\python.exe scripts/discovery_coverage.py
    ..\\.venv\\Scripts\\python.exe scripts/discovery_coverage.py --out reports/discovery-coverage.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import func, select  # noqa: E402

from app.core.db import SessionLocal  # noqa: E402
from app.models.corpus import DiscoveryCandidate, Tender  # noqa: E402


def _normalise(url: str) -> str:
    value = (url or "").strip()
    return value.split("#", 1)[0].rstrip("/")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="write the report JSON here")
    parser.add_argument("--samples", type=int, default=10)
    args = parser.parse_args()

    with SessionLocal() as session:
        tenders = list(
            session.scalars(
                select(Tender).where(
                    Tender.deleted_at.is_(None),
                    Tender.merged_into_tender_id.is_(None),
                )
            ).all()
        )
        candidates = list(
            session.scalars(select(DiscoveryCandidate)).all()
        )
        total_rows = session.scalar(
            select(func.count()).select_from(DiscoveryCandidate)
        )

        per_url: dict[str, dict[str, Any]] = {}
        reasons: Counter[str] = Counter()
        for row in candidates:
            url = _normalise(row.url)
            if not url:
                continue
            entry = per_url.setdefault(
                url,
                {
                    "url": url,
                    "kind": row.kind,
                    "outcomes": Counter(),
                    "reasons": Counter(),
                },
            )
            entry["outcomes"][row.outcome] += 1
            if row.outcome != "stored":
                entry["reasons"][row.reason or "(no reason)"] += 1
                reasons[row.reason or "(no reason)"] += 1

        kinds: Counter[str] = Counter()
        outcomes: Counter[str] = Counter()
        notices: Counter[str] = Counter()
        conflicting = 0
        stored_notice_urls: set[str] = set()
        rejected_notice_urls: set[str] = set()
        for entry in per_url.values():
            kinds[entry["kind"]] += 1
            seen = set(entry["outcomes"])
            if "stored" in seen:
                outcomes["stored"] += 1
                if entry["kind"] == "tender_candidate":
                    stored_notice_urls.add(entry["url"])
            if "rejected" in seen:
                outcomes["rejected_only"] += "stored" not in seen
                if entry["kind"] == "tender_candidate":
                    rejected_notice_urls.add(entry["url"])
            if "unreadable" in seen:
                outcomes["unreadable"] += 1
            if "stored" in seen and ("rejected" in seen or "unreadable" in seen):
                conflicting += 1

        tender_urls = {
            _normalise(tender.source_url)
            for tender in tenders
            if tender.source_url
        }
        tender_urls.discard("")
        missing_candidate = sorted(tender_urls - stored_notice_urls)
        dangling_stored = sorted(stored_notice_urls - tender_urls)

        report = {
            "rows": {
                "candidate_rows": int(total_rows or 0),
                "distinct_urls": len(per_url),
                "tenders": len(tenders),
                "tenders_with_source_url": len(tender_urls),
            },
            "by_kind": dict(kinds),
            "distinct_by_outcome": dict(outcomes),
            "conflicting_urls": conflicting,
            "notices": {
                "stored_urls": len(stored_notice_urls),
                "rejected_urls": len(rejected_notice_urls),
                "rejected_and_never_stored": len(rejected_notice_urls - stored_notice_urls),
                "tenders_without_candidate": len(missing_candidate),
                "stored_without_live_tender": len(dangling_stored),
                "tenders_without_candidate_examples": missing_candidate[: args.samples],
                "stored_without_live_tender_examples": dangling_stored[: args.samples],
            },
            "rejection_reasons": [
                {"reason": reason, "rows": count}
                for reason, count in reasons.most_common(25)
            ],
        }

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"wrote {args.out}")

    rows = report["rows"]
    notices = report["notices"]
    print(f"candidate rows      {rows['candidate_rows']}")
    print(f"distinct URLs       {rows['distinct_urls']} ({report['by_kind']})")
    print(f"tenders             {rows['tenders']} ({rows['tenders_with_source_url']} with a source URL)")
    print(f"distinct outcomes   {report['distinct_by_outcome']}")
    print(f"conflicting URLs    {report['conflicting_urls']}")
    print()
    print(f"notice URLs stored  {notices['stored_urls']}")
    print(f"rejected, never     {notices['rejected_and_never_stored']}")
    print(f"tenders w/o row     {notices['tenders_without_candidate']}")
    print(f"stored w/o tender   {notices['stored_without_live_tender']}")
    print()
    print("rejection reasons")
    for item in report["rejection_reasons"][:10]:
        print(f"  {item['rows']:>6}  {item['reason'][:100]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
