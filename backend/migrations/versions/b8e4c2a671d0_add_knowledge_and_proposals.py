"""Add knowledge chunks and immutable proposal revisions."""

from alembic import op

revision = "b8e4c2a671d0"
down_revision = "9a4f71c2e605"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE clientlaunch.document_chunks (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            organization_id uuid NOT NULL,
            document_version_id uuid NOT NULL,
            kind text NOT NULL DEFAULT 'knowledge',
            ordinal integer NOT NULL,
            page_start integer NOT NULL,
            page_end integer NOT NULL,
            section text,
            chunk_text text NOT NULL,
            embedding extensions.vector(768) NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_document_chunks_organization_id_document_version_id_ordinal
                UNIQUE (organization_id, document_version_id, ordinal),
            FOREIGN KEY (organization_id, document_version_id, kind)
                REFERENCES clientlaunch.document_versions (organization_id, id, kind) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT ck_document_chunks_knowledge_only CHECK (kind = 'knowledge'),
            CONSTRAINT ck_document_chunks_ordered_location
                CHECK (ordinal > 0 AND page_start > 0 AND page_end >= page_start),
            CONSTRAINT ck_document_chunks_nonblank_content
                CHECK (chunk_text ~ '[^[:space:]]' AND (section IS NULL OR section ~ '[^[:space:]]'))
        )
    """)
    op.execute("""
        CREATE TABLE clientlaunch.proposal_revisions (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            organization_id uuid NOT NULL,
            initiation_id uuid NOT NULL,
            contract_revision_id uuid NOT NULL,
            revision_no integer NOT NULL,
            schema_version smallint NOT NULL,
            plan jsonb NOT NULL,
            validation_report jsonb NOT NULL,
            validation_status text NOT NULL,
            created_by uuid,
            source text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_proposal_revisions_organization_id_initiation_id_id
                UNIQUE (organization_id, initiation_id, id),
            CONSTRAINT uq_proposal_revisions_organization_id_initiation_id_revision_no
                UNIQUE (organization_id, initiation_id, revision_no),
            FOREIGN KEY (organization_id, initiation_id, contract_revision_id)
                REFERENCES clientlaunch.contract_revisions (organization_id, initiation_id, id)
                ON DELETE RESTRICT ON UPDATE RESTRICT,
            FOREIGN KEY (organization_id, created_by)
                REFERENCES clientlaunch.profiles (organization_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT ck_proposal_revisions_positive_versions CHECK (revision_no > 0 AND schema_version > 0),
            CONSTRAINT ck_proposal_revisions_payload_objects
                CHECK (jsonb_typeof(plan) = 'object' AND jsonb_typeof(validation_report) = 'object'),
            CONSTRAINT ck_proposal_revisions_validation_status_valid CHECK (validation_status IN ('valid', 'invalid')),
            CONSTRAINT ck_proposal_revisions_source_valid CHECK (source IN ('initial', 'repair', 'manager_edit')),
            CONSTRAINT ck_proposal_revisions_manager_edit_actor CHECK (source <> 'manager_edit' OR created_by IS NOT NULL)
        )
    """)
    op.execute("CREATE INDEX ix_proposal_revisions_contract ON "
               "clientlaunch.proposal_revisions (organization_id, initiation_id, contract_revision_id)")
    op.execute("GRANT SELECT ON TABLE clientlaunch.document_chunks, clientlaunch.proposal_revisions "
               "TO clientlaunch_runtime")
    op.execute("GRANT INSERT (organization_id, document_version_id, ordinal, page_start, page_end, section, "
               "chunk_text, embedding) ON TABLE clientlaunch.document_chunks TO clientlaunch_runtime")
    op.execute("GRANT INSERT (id, organization_id, initiation_id, contract_revision_id, revision_no, schema_version, "
               "plan, validation_report, validation_status, created_by, source) "
               "ON TABLE clientlaunch.proposal_revisions TO clientlaunch_runtime")
    op.execute("GRANT INSERT (embedding_model, embedding_dimensions, embedding_format), UPDATE (is_active) "
               "ON TABLE clientlaunch.document_versions TO clientlaunch_runtime")


def downgrade() -> None:
    op.execute("REVOKE INSERT (embedding_model, embedding_dimensions, embedding_format), UPDATE (is_active) "
               "ON TABLE clientlaunch.document_versions FROM clientlaunch_runtime")
    op.drop_table("proposal_revisions", schema="clientlaunch")
    op.drop_table("document_chunks", schema="clientlaunch")
