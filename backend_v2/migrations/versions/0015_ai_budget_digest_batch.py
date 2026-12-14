"""AI call budget and learned-note batching.

Revision ID: 0015_ai_budget_digest_batch
Revises: 0014_search_prefilter
Create Date: 2026-12-07

Two durable facts are added:

* ``ai_call_events`` records every provider call, so the per-company and global
  budgets are a sum over a window rather than a counter that a crashed worker
  can lose track of.
* ``generate_company_digest`` is a new job kind: the learned note is rewritten
  in batches at local midnight instead of on every feedback click, and a job is
  the durable place to wait for that time.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0015_ai_budget_digest_batch"
down_revision: Union[str, None] = "0014_search_prefilter"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_call_events (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
            kind text NOT NULL,
            calls integer NOT NULL DEFAULT 1 CHECK (calls >= 0),
            occurred_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS ix_ai_call_events_company_occurred
            ON ai_call_events (company_id, occurred_at);
        CREATE INDEX IF NOT EXISTS ix_ai_call_events_occurred
            ON ai_call_events (occurred_at);

        CREATE TABLE IF NOT EXISTS company_digest_schedule (
            company_id uuid PRIMARY KEY REFERENCES companies(id) ON DELETE CASCADE,
            pending integer NOT NULL DEFAULT 0 CHECK (pending >= 0),
            due_at timestamptz,
            updated_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS ix_company_digest_schedule_due
            ON company_digest_schedule (due_at)
            WHERE due_at IS NOT NULL;
        """
    )
    op.execute("ALTER TABLE jobs DROP CONSTRAINT IF EXISTS ck_jobs_kind;")
    op.execute(
        """
        ALTER TABLE jobs ADD CONSTRAINT ck_jobs_kind CHECK (kind IN
            ('scrape_portal','sweep_portal','classify_corpus',
             'fetch_documents','refresh_tender',
             'extract_requirements','snapshot_tender',
             'revalidate_citations','send_reminders',
             'extract_company_document','judge_tender_similarity',
             'drain_similarity','generate_company_digest'));
        """
    )


def downgrade() -> None:
    op.execute("DELETE FROM runs WHERE job_id IN "
               "(SELECT id FROM jobs WHERE kind = 'generate_company_digest');")
    op.execute("DELETE FROM jobs WHERE kind = 'generate_company_digest';")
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
        DROP INDEX IF EXISTS ix_company_digest_schedule_due;
        DROP TABLE IF EXISTS company_digest_schedule;
        DROP INDEX IF EXISTS ix_ai_call_events_occurred;
        DROP INDEX IF EXISTS ix_ai_call_events_company_occurred;
        DROP TABLE IF EXISTS ai_call_events;
        """
    )
