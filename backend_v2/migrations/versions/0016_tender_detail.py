"""The tender detail: what the portal stated, kept once.

Revision ID: 0016_tender_detail
Revises: 0015_ai_budget_digest_batch
Create Date: 2026-12-10

Three durable facts are added:

* ``tender_details`` holds one ``tender-info-details`` read per tender, with the
  whole response alongside the mapped fields so a later mapping fix is applied
  to what was read rather than guessed from columns.
* ``tender_document_refs`` is the portal's own list of a tender's files — code,
  name, type, size, signer. The list is free; the bytes are not, so these are
  not ``tender_documents`` rows and carry no hash or storage path.
* ``tender_locators.portal_work_item_id`` is the opaque handle the detail call
  takes. It is a locator, not an identity: ``portal_tender_id`` stays the key.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0016_tender_detail"
down_revision: Union[str, None] = "0015_ai_budget_digest_batch"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE tender_locators ADD COLUMN IF NOT EXISTS portal_work_item_id text;")
    # The detail pass is its own job: it is bounded, it runs after a listing
    # pass rather than inside it, and it can be retried on its own.
    op.execute("ALTER TABLE jobs DROP CONSTRAINT IF EXISTS ck_jobs_kind;")
    op.execute(
        """
        ALTER TABLE jobs ADD CONSTRAINT ck_jobs_kind CHECK (kind IN
            ('scrape_portal','sweep_portal','fetch_tender_details',
             'classify_corpus','fetch_documents','refresh_tender',
             'extract_requirements','snapshot_tender',
             'revalidate_citations','send_reminders',
             'extract_company_document','judge_tender_similarity',
             'drain_similarity','generate_company_digest'));
        """
    )
    # A detail read is a stronger provenance than a listing row and weaker than
    # a document a person uploaded, so it needs its own value.
    op.execute("ALTER TABLE tenders DROP CONSTRAINT IF EXISTS ck_tenders_extracted_from;")
    op.execute(
        """
        ALTER TABLE tenders ADD CONSTRAINT ck_tenders_extracted_from
            CHECK (extracted_from IN
                ('listing_table','search_result','notice_page','manual_upload',
                 'tender_detail'));
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS tender_details (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tender_id uuid NOT NULL UNIQUE REFERENCES tenders(id) ON DELETE CASCADE,
            work_item_id text NOT NULL,
            portal_tender_id text,
            content jsonb NOT NULL,
            qualification jsonb,
            qualification_stated boolean NOT NULL DEFAULT false,
            raw_content jsonb,
            raw_qualification jsonb,
            content_sha256 text,
            fetched_at timestamptz NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS ix_tender_details_portal_tender
            ON tender_details (portal_tender_id);

        CREATE TABLE IF NOT EXISTS tender_document_refs (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tender_id uuid NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
            doc_code text NOT NULL,
            source text NOT NULL,
            filename text,
            doc_type text,
            description text,
            size_kb numeric(12,2),
            signer text,
            signed_on text,
            cover_no integer,
            cover_type text,
            zip_name text,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_tender_document_refs_code UNIQUE (tender_id, doc_code)
        );
        CREATE INDEX IF NOT EXISTS ix_tender_document_refs_tender
            ON tender_document_refs (tender_id);
        """
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM runs WHERE job_id IN "
        "(SELECT id FROM jobs WHERE kind = 'fetch_tender_details');"
    )
    op.execute("DELETE FROM jobs WHERE kind = 'fetch_tender_details';")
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
    op.execute(
        "UPDATE tenders SET extracted_from = 'listing_table' "
        "WHERE extracted_from = 'tender_detail';"
    )
    op.execute("ALTER TABLE tenders DROP CONSTRAINT IF EXISTS ck_tenders_extracted_from;")
    op.execute(
        """
        ALTER TABLE tenders ADD CONSTRAINT ck_tenders_extracted_from
            CHECK (extracted_from IN
                ('listing_table','search_result','notice_page','manual_upload'));
        """
    )
    op.execute(
        """
        DROP INDEX IF EXISTS ix_tender_document_refs_tender;
        DROP TABLE IF EXISTS tender_document_refs;
        DROP INDEX IF EXISTS ix_tender_details_portal_tender;
        DROP TABLE IF EXISTS tender_details;
        ALTER TABLE tender_locators DROP COLUMN IF EXISTS portal_work_item_id;
        """
    )
