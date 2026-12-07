"""Allow the automatic AI review job and index its change feed

Revision ID: 0013_similarity_drain
Revises: 0012_feedback_digest
Create Date: 2026-12-04

The AI review is a durable background job, not a browser timer, so the job
kind check has to accept ``drain_similarity``. The page patches cards in place
by asking which of its tenders changed since a cursor, which is a
``(company_id, updated_at)`` lookup on the judgment and verdict tables.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0013_similarity_drain"
down_revision: Union[str, None] = "0012_feedback_digest"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE jobs DROP CONSTRAINT IF EXISTS ck_jobs_kind;")
    op.execute(
        """
        ALTER TABLE jobs ADD CONSTRAINT ck_jobs_kind CHECK (kind IN
            ('scrape_portal','sweep_portal','classify_corpus',
             'fetch_documents','refresh_tender',
             'extract_requirements','snapshot_tender',
             'revalidate_citations','send_reminders',
             'extract_company_document','judge_tender_similarity',
             'drain_similarity'));
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_similarity_judgments_company_updated
            ON tender_similarity_judgments (company_id, updated_at);
        CREATE INDEX IF NOT EXISTS ix_verdicts_company_updated
            ON company_tender_verdicts (company_id, updated_at);
        CREATE INDEX IF NOT EXISTS ix_company_tenders_company_updated
            ON company_tenders (company_id, updated_at);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX IF EXISTS ix_company_tenders_company_updated;
        DROP INDEX IF EXISTS ix_verdicts_company_updated;
        DROP INDEX IF EXISTS ix_similarity_judgments_company_updated;
        """
    )
    op.execute(
        "DELETE FROM runs WHERE job_id IN "
        "(SELECT id FROM jobs WHERE kind = 'drain_similarity');"
    )
    op.execute("DELETE FROM jobs WHERE kind = 'drain_similarity';")
    op.execute("ALTER TABLE jobs DROP CONSTRAINT IF EXISTS ck_jobs_kind;")
    op.execute(
        """
        ALTER TABLE jobs ADD CONSTRAINT ck_jobs_kind CHECK (kind IN
            ('scrape_portal','sweep_portal','classify_corpus',
             'fetch_documents','refresh_tender',
             'extract_requirements','snapshot_tender',
             'revalidate_citations','send_reminders',
             'extract_company_document','judge_tender_similarity'));
        """
    )
