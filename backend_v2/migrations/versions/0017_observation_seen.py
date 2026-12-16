"""A re-sighting is not an update: the ``seen`` outcome.

Revision ID: 0017_observation_seen
Revises: 0016_tender_detail
Create Date: 2026-12-15

A sweep reads the same listing page every night, so most of what it sees is a
tender the corpus already holds with the same content. That was being written
down as ``updated``, which made "updated 70" mean "read the same page twice" and
made any open tender look freshly changed.

Three outcomes are now distinct, and both audit trails say which one happened:

* ``stored`` — the corpus did not have this tender;
* ``updated`` — it had it, and a content field actually moved;
* ``seen`` — it had it, and this read said exactly what the row already said.

``updated`` is added to ``discovery_candidates`` at the same time, because that
table has always recorded the outcome of a candidate and could not previously
express a change.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0017_observation_seen"
down_revision: Union[str, None] = "0016_tender_detail"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


#: The full set of outcomes after this migration. Spelled out rather than
#: derived, because a check constraint is the schema's own statement of what a
#: value may be and must not follow a Python list around.
OBSERVATION_OUTCOMES = (
    "stored",
    "updated",
    "seen",
    "rejected",
    "missing",
    "terminated",
    "unreadable",
)
CANDIDATE_OUTCOMES = ("stored", "updated", "seen", "rejected", "unreadable", "unlinked")


def _values(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    op.execute(
        "ALTER TABLE tender_observations "
        "DROP CONSTRAINT IF EXISTS ck_tender_observations_outcome;"
    )
    op.execute(
        "ALTER TABLE tender_observations ADD CONSTRAINT "
        "ck_tender_observations_outcome CHECK (outcome IN "
        f"({_values(OBSERVATION_OUTCOMES)}));"
    )
    op.execute(
        "ALTER TABLE discovery_candidates "
        "DROP CONSTRAINT IF EXISTS ck_discovery_candidates_outcome;"
    )
    op.execute(
        "ALTER TABLE discovery_candidates ADD CONSTRAINT "
        "ck_discovery_candidates_outcome CHECK (outcome IN "
        f"({_values(CANDIDATE_OUTCOMES)}));"
    )


def downgrade() -> None:
    # ``seen`` rows are re-sightings the corpus also holds in ``tenders``, so
    # they are re-labelled ``updated`` rather than deleted: the sighting did
    # happen, and the older vocabulary had no third word for it.
    op.execute("UPDATE tender_observations SET outcome = 'updated' WHERE outcome = 'seen';")
    op.execute("UPDATE discovery_candidates SET outcome = 'stored' WHERE outcome = 'updated';")
    op.execute("UPDATE discovery_candidates SET outcome = 'stored' WHERE outcome = 'seen';")
    op.execute(
        "ALTER TABLE tender_observations "
        "DROP CONSTRAINT IF EXISTS ck_tender_observations_outcome;"
    )
    op.execute(
        "ALTER TABLE tender_observations ADD CONSTRAINT "
        "ck_tender_observations_outcome CHECK (outcome IN "
        "('stored','updated','rejected','missing','terminated','unreadable'));"
    )
    op.execute(
        "ALTER TABLE discovery_candidates "
        "DROP CONSTRAINT IF EXISTS ck_discovery_candidates_outcome;"
    )
    op.execute(
        "ALTER TABLE discovery_candidates ADD CONSTRAINT "
        "ck_discovery_candidates_outcome CHECK (outcome IN "
        "('stored','rejected','unreadable','unlinked'));"
    )
