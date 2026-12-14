"""Index the word prefilter the tender list runs on every read

Revision ID: 0014_search_prefilter
Revises: 0013_similarity_drain
Create Date: 2026-12-05

The read-time gate needs every tender whose work text contains any word a
profile term names, and that is a superset narrowing rather than the gate
itself. Turning hundreds of profile words into hundreds of ILIKE conditions
made the query a sequential scan (seconds on a few thousand rows). A GIN index
over the normalized work words lets one ``to_tsquery`` with an OR of those
words answer the same question through the index.

The index expression must stay identical to ``_search_document`` in
``app/repositories/corpus.py``; the lowercasing and ``[^a-z0-9]+`` collapse
make the full-text tokens equal to the gate's own normalized words.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0014_search_prefilter"
down_revision: Union[str, None] = "0013_similarity_drain"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_tenders_search_tsv ON tenders USING gin (
            to_tsvector(
                'simple',
                regexp_replace(
                    lower(
                        coalesce(work_title, '') || ' ' ||
                        coalesce(work_type, '') || ' ' ||
                        coalesce(location, '')
                    ),
                    '[^a-z0-9]+', ' ', 'g'
                )
            )
        );
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_tenders_search_tsv;")
