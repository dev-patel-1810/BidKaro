"""The listing sweep's status surface.

The sweep itself is exercised in ``test_portal_sweep_feed.py`` (what it stores)
and ``test_portal_sweep_job.py`` (what the job reports). This file keeps the one
thing the page reads: the last sweep's own counts, so "swept at 2am, 41 pages,
312 rows, 96 stored" is visible without opening a log.
"""

from __future__ import annotations

from app.core.db import SessionLocal


def test_the_status_says_what_the_last_sweep_did():
    from app.discovery.service import SWEEP_KIND, DiscoveryService
    from app.repositories.work import RunRepository
    from app.services.jobs import JobService

    with SessionLocal() as session:
        job, created = JobService(session).enqueue(kind=SWEEP_KIND, lane="browser")
        assert created is True
        run = RunRepository(session).start(kind=SWEEP_KIND, job_id=job.id)
        RunRepository(session).finish(
            run,
            status="done",
            metrics={"pages": 3, "rows_seen": 41, "stored": 12},
            notes="Read 3 page(s) (41 rows); stored 12 new and updated 0.",
        )
        session.commit()
        status = DiscoveryService(session).sweep_status()

    # A sweep reports counts, not just a state: the page can say what the run
    # did without anyone opening a log.
    assert status["last_sweep"].id == job.id
    assert status["last_summary"]["state"] == "done"
    assert status["last_summary"]["metrics"]["pages"] == 3
    assert status["last_summary"]["metrics"]["stored"] == 12
    assert "3 page(s)" in status["last_summary"]["notes"]
    # The caps describe a paged feed, not a per-organisation walk.
    assert status["caps"]["page_size"] >= 1
    assert "max_notices" not in status["caps"]
