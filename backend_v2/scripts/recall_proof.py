"""Exhaustive recall proof over the whole corpus, with the human labels we have.

This is the Phase-5 proof, not a benchmark fixture. It classifies **every**
tender in the database (open and closed), then measures the matcher against the
company's own recorded decisions - a save is a positive label, "not relevant" is
a negative one. No label is invented and nothing is written.

It reports, side by side:

* the raw rules ladder (the baseline, without feedback and without the AI);
* the rules ladder with the company's negative feedback applied;
* the final answer the list would show (feedback + the five AI states).

Two invariants are assertions, not statistics:

* ``prefilter.lost == 0`` - no row the SQL prefilter dropped would have been
  shown by the gate;
* ``ai.hidden_with_yes == 0`` - no hidden row carries a current, anchored yes.

Recall is counted over **labels that could still be listed** (an open, active
notice). A closed notice is not a recall miss: the deadline filter, not the
matcher, removed it, and the script reports those labels separately. Precision
needs at least one open negative label; with none it says ``null`` and why,
rather than printing a made-up number.

Run (from backend_v2, using the repository venv):

    ..\\.venv\\Scripts\\python.exe scripts/recall_proof.py --company "DCS ltd"
    ..\\.venv\\Scripts\\python.exe scripts/recall_proof.py --company "DCS ltd" --out reports/recall-proof.json

The exit code is 2 when an invariant fails or a labelled positive that could
still be listed is not shown. That is the alert: a real false negative.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.core.db import SessionLocal  # noqa: E402
from app.core.time import utcnow  # noqa: E402
from app.discovery.audit import RecallAudit  # noqa: E402
from app.discovery.relevance import (  # noqa: E402
    RULES_VERSION,
    profile_signature,
)
from app.models.corpus import Tender  # noqa: E402
from app.models.identity import Company  # noqa: E402
from app.models.understanding import TenderSimilarityJudgment  # noqa: E402
from app.repositories.intelligence import (  # noqa: E402
    FeedbackRepository,
    stable_hash,
    tender_content_hash,
    verdict_input_hash,
)
from app.services.company_digest import DIGEST_VERSION, DigestService  # noqa: E402
from app.services.similarity import (  # noqa: E402
    AI_STATE_HIDDEN,
    SIMILARITY_VERSION,
    ai_state_for,
    judgment_is_current,
)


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


def _is_listable(tender: Tender, now: datetime) -> bool:
    """The deadline and cycle filters, independent of relevance and dismissal."""

    if tender.deleted_at is not None or tender.merged_into_tender_id is not None:
        return False
    if tender.cycle_state != "active":
        return False
    return tender.closing_at is None or tender.closing_at > now


def _rate(hit: int, total: int) -> float | None:
    return round(hit / total, 4) if total else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--company", help="company name or id (default: the first)")
    parser.add_argument("--out", type=Path, help="write the report JSON here")
    args = parser.parse_args()

    with SessionLocal() as session:
        company = _pick_company(session, args.company)
        audit = RecallAudit(session)
        inputs = audit._inputs(company)
        settings = audit.settings
        now = utcnow()

        digest_signature = (
            DigestService(session).current_signature(company.id)
            if settings.feedback_enabled
            else ""
        )
        feedback_repo = FeedbackRepository(session)
        negative = (
            feedback_repo.negative_work_types(company.id)
            if settings.feedback_enabled
            else {}
        )
        labels = {
            row.tender_id: row
            for row in feedback_repo.list_for_company(company.id, active_only=True)
        }
        judgments = {
            row.tender_id: row
            for row in session.scalars(
                select(TenderSimilarityJudgment).where(
                    TenderSimilarityJudgment.company_id == company.id
                )
            ).all()
        }
        judged_current = sum(
            1
            for judgment in judgments.values()
            if judgment_is_current(judgment, digest_signature)
        )
        cached = audit.verdicts.get_many(
            company.id,
            list(session.scalars(select(Tender.id).where(Tender.deleted_at.is_(None))).all()),
        )
        profile_hash = stable_hash(
            profile_signature(
                company,
                understanding_terms=inputs["understanding_terms"],
                brief_terms=inputs["brief_terms"],
            )
        )
        feedback_hash = stable_hash(
            [(str(row.tender_id), row.verdict) for row in labels.values()]
        )

        tenders = list(
            session.scalars(
                select(Tender).where(
                    Tender.deleted_at.is_(None),
                    Tender.merged_into_tender_id.is_(None),
                )
            ).all()
        )

        by_tier: Counter[str] = Counter()
        by_bucket: Counter[str] = Counter()
        by_state: Counter[str] = Counter()
        lost: list[dict[str, Any]] = []
        hidden_with_yes: list[dict[str, Any]] = []
        invalid_cache = 0

        labelled: list[dict[str, Any]] = []
        for tender in tenders:
            raw = audit._classify(company, tender, inputs, {})
            final = audit._classify(company, tender, inputs, negative)
            judgment = judgments.get(tender.id)
            label = labels.get(tender.id)
            state = ai_state_for(
                final,
                judgment,
                digest_signature,
                human_relevant=bool(
                    label is not None and label.verdict == "relevant"
                ),
            )
            by_tier[str(raw.get("tier"))] += 1
            by_bucket[str(raw.get("bucket"))] += 1
            by_state[state] += 1

            if raw.get("bucket") != "hidden" and final.get("bucket") == "hidden":
                lost.append(
                    {
                        "tender_id": str(tender.id),
                        "title": tender.work_title,
                        "tier": raw.get("tier"),
                    }
                )

            if (
                state == AI_STATE_HIDDEN
                and judgment is not None
                and judgment.answer == "yes"
                and judgment_is_current(judgment, digest_signature)
            ):
                hidden_with_yes.append(
                    {"tender_id": str(tender.id), "title": tender.work_title}
                )

            cached_row = cached.get(tender.id)
            if cached_row is not None:
                key = verdict_input_hash(
                    profile_hash=profile_hash,
                    tender_content_hash=tender_content_hash(tender),
                    feedback_hash=feedback_hash,
                    rules_version=RULES_VERSION,
                )
                if cached_row.input_hash != key or cached_row.rules_version != RULES_VERSION:
                    invalid_cache += 1

            label = labels.get(tender.id)
            if label is None:
                continue
            listable = _is_listable(tender, now)
            baseline_visible = raw.get("bucket") != "hidden"
            rules_visible = final.get("bucket") != "hidden"
            shown = rules_visible and state != AI_STATE_HIDDEN
            labelled.append(
                {
                    "tender_id": str(tender.id),
                    "title": tender.work_title,
                    "label": label.verdict,
                    "listable": listable,
                    "tier": raw.get("tier"),
                    "ai_state": state,
                    "baseline_visible": baseline_visible,
                    "rules_visible": rules_visible,
                    "shown": shown,
                }
            )

        def metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
            positives = [row for row in rows if row["label"] == "relevant"]
            negatives = [row for row in rows if row["label"] != "relevant"]
            pos_shown = sum(1 for row in positives if row["shown"])
            neg_shown = sum(1 for row in negatives if row["shown"])
            return {
                "positives": len(positives),
                "positives_shown": pos_shown,
                "recall": _rate(pos_shown, len(positives)),
                "false_negative_rate": _rate(len(positives) - pos_shown, len(positives)),
                "negatives": len(negatives),
                "negatives_shown": neg_shown,
                # Precision needs a labelled negative in the denominator. With
                # none, 1.0 would be arithmetic, not evidence, so it is None.
                "precision": _rate(pos_shown, pos_shown + neg_shown) if negatives else None,
                "precision_note": (
                    "no labelled negative can still be listed, so precision is undefined"
                    if not negatives
                    else None
                ),
                "baseline_recall": _rate(
                    sum(1 for row in positives if row["baseline_visible"]),
                    len(positives),
                ),
                "baseline_negatives_shown": sum(
                    1 for row in negatives if row["baseline_visible"]
                ),
                "rules_recall": _rate(
                    sum(1 for row in positives if row["rules_visible"]),
                    len(positives),
                ),
            }

        listable_rows = [row for row in labelled if row["listable"]]
        report = {
            "generated_at": now.isoformat(),
            "company": {"id": str(company.id), "name": company.name},
            "rules_version": RULES_VERSION,
            "similarity_version": SIMILARITY_VERSION,
            "digest_version": DIGEST_VERSION,
            "digest_signature": digest_signature,
            "brief": {
                "stored": inputs["stored"] is not None,
                "version": getattr(inputs["stored"], "version", None),
                "counts": {role: len(values) for role, values in inputs["brief_terms"].items()},
                "frozen": True,
            },
            "corpus": {
                "total": len(tenders),
                "listable": sum(1 for tender in tenders if _is_listable(tender, now)),
                "by_tier": dict(sorted(by_tier.items(), key=lambda pair: int(pair[0]))),
                "by_bucket": dict(by_bucket),
                "by_ai_state": dict(by_state),
            },
            "cache": {
                "rows_for_company": len(cached),
                "invalid": invalid_cache,
            },
            "judgments": {
                "stored": len(judgments),
                "current": judged_current,
                "stale": len(judgments) - judged_current,
                "note": (
                    "a stale judgment is ignored and re-opens as pending; the "
                    "final answer is rules-only until the bounded pass re-judges"
                    if judged_current < len(judgments)
                    else None
                ),
            },
            "prefilter": {"lost": len(lost), "examples": lost[:10]},
            "ai": {"hidden_with_yes": len(hidden_with_yes), "examples": hidden_with_yes[:10]},
            "labels": {
                "total": len(labelled),
                "listable": len(listable_rows),
                "all": metrics(labelled),
                "listable_only": metrics(listable_rows),
                "rows": labelled,
            },
            "alerts": [],
        }

        if lost:
            report["alerts"].append(
                f"{len(lost)} row(s) were dropped by the prefilter that the gate would show."
            )
        if hidden_with_yes:
            report["alerts"].append(
                f"{len(hidden_with_yes)} hidden row(s) carry a current AI yes."
            )
        missed = [
            row
            for row in listable_rows
            if row["label"] == "relevant" and not row["shown"]
        ]
        if missed:
            report["alerts"].append(
                f"{len(missed)} labelled positive(s) that could still be listed are not shown."
            )

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"wrote {args.out}")

    corpus = report["corpus"]
    labels = report["labels"]
    print(f"company        {report['company']['name']}")
    print(f"corpus         {corpus['total']} total, {corpus['listable']} listable")
    print(f"rules tiers    {corpus['by_tier']}")
    print(f"ai states      {corpus['by_ai_state']}")
    print(f"labels         {labels['total']} recorded, {labels['listable']} still listable")
    for scope in ("all", "listable_only"):
        row = labels[scope]
        print(
            f"  {scope:<14} recall={row['recall']} fnr={row['false_negative_rate']} "
            f"precision={row['precision']} "
            f"(+{row['positives_shown']}/{row['positives']}, "
            f"-{row['negatives_shown']}/{row['negatives']})"
        )
    print(f"prefilter lost {report['prefilter']['lost']}")
    print(f"hidden w/ yes  {report['ai']['hidden_with_yes']}")
    judged = report["judgments"]
    print(
        f"judgments      {judged['current']} current, {judged['stale']} stale "
        f"of {judged['stored']} stored"
    )
    if report["alerts"]:
        for alert in report["alerts"]:
            print(f"ALERT {alert}")
        return 2
    print("OK    invariants hold and every listable labelled positive is shown")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
