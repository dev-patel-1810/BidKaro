"""Relevance feedback expiry, the learned digest and its judgment cache key

Revision ID: 0012_feedback_digest
Revises: 0011_read_path_indexes
Create Date: 2026-12-02

A human decision now has a rolling expiry: it counts until it has not been
re-affirmed for the configured window. The learned digest is a versioned prose
note built from those decisions, and a judgment records the digest signature it
was produced under so a new note re-opens the rows an older one hid.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0012_feedback_digest"
down_revision: Union[str, None] = "0011_read_path_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE company_relevance_feedback
            ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'save';
        ALTER TABLE company_relevance_feedback
            ADD COLUMN IF NOT EXISTS last_affirmed_at timestamptz;
        ALTER TABLE company_relevance_feedback
            ADD COLUMN IF NOT EXISTS expires_at timestamptz;
        UPDATE company_relevance_feedback
           SET last_affirmed_at = created_at
         WHERE last_affirmed_at IS NULL;
        UPDATE company_relevance_feedback
           SET expires_at = created_at + interval '182 days'
         WHERE expires_at IS NULL;
        ALTER TABLE company_relevance_feedback
            ALTER COLUMN last_affirmed_at SET NOT NULL;
        ALTER TABLE company_relevance_feedback
            ALTER COLUMN expires_at SET NOT NULL;
        CREATE INDEX IF NOT EXISTS ix_company_relevance_feedback_expires_at
            ON company_relevance_feedback (company_id, expires_at);
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS company_relevance_digests (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            version integer NOT NULL,
            is_current boolean NOT NULL DEFAULT false,
            source_kind text NOT NULL DEFAULT 'generated',
            payload jsonb NOT NULL DEFAULT '{}'::jsonb,
            prompt_version text,
            created_by uuid REFERENCES users(id) ON DELETE SET NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_company_relevance_digests_company_version
                UNIQUE (company_id, version)
        );
        CREATE INDEX IF NOT EXISTS ix_company_relevance_digests_company_id
            ON company_relevance_digests (company_id);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_company_relevance_digests_current
            ON company_relevance_digests (company_id) WHERE is_current;
        """
    )
    op.execute(
        """
        ALTER TABLE tender_similarity_judgments
            ADD COLUMN IF NOT EXISTS digest_signature text;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE tender_similarity_judgments
            DROP COLUMN IF EXISTS digest_signature;
        """
    )
    op.execute("DROP TABLE IF EXISTS company_relevance_digests;")
    op.execute(
        """
        DROP INDEX IF EXISTS ix_company_relevance_feedback_expires_at;
        ALTER TABLE company_relevance_feedback
            DROP COLUMN IF EXISTS expires_at;
        ALTER TABLE company_relevance_feedback
            DROP COLUMN IF EXISTS last_affirmed_at;
        ALTER TABLE company_relevance_feedback
            DROP COLUMN IF EXISTS source;
        """
    )
