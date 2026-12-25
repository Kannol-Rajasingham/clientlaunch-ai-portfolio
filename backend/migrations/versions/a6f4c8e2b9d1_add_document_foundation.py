"""Add document identity and versions.

Revision ID: a6f4c8e2b9d1
"""

from alembic import op
import sqlalchemy as sa

revision: str = "a6f4c8e2b9d1"
down_revision: str = "1b73a4e2c9d6"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.create_table(
        "documents",
        sa.Column("id", sa.Uuid(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_documents")),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_documents_organization_id_id")),
        sa.UniqueConstraint("organization_id", "id", "kind", name=op.f("uq_documents_organization_id_id_kind")),
        sa.ForeignKeyConstraint(
            ("organization_id",), ("clientlaunch.organizations.id",),
            name=op.f("fk_documents_organization_id_organizations"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("organization_id", "created_by"), ("clientlaunch.profiles.organization_id", "clientlaunch.profiles.id"),
            name=op.f("fk_documents_organization_id_created_by_profiles"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.CheckConstraint("kind IN ('sow', 'knowledge')", name=op.f("ck_documents_kind_valid")),
        sa.CheckConstraint("title ~ '[^[:space:]]'", name=op.f("ck_documents_title_nonblank")),
        schema="clientlaunch",
    )
    op.create_index("ix_documents_library", "documents", ["organization_id", "kind", sa.text("created_at DESC"), "id"],
                    schema="clientlaunch")
    op.create_table(
        "document_versions",
        sa.Column("id", sa.Uuid(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("bucket", sa.Text(), nullable=False),
        sa.Column("object_key", sa.Text(), nullable=False),
        sa.Column("sha256", sa.CHAR(64), nullable=False),
        sa.Column("byte_size", sa.BigInteger(), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'uploaded'")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("embedding_model", sa.Text(), nullable=True),
        sa.Column("embedding_dimensions", sa.SmallInteger(), nullable=True),
        sa.Column("embedding_format", sa.Text(), nullable=True),
        sa.Column("processing_token", sa.Uuid(), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_document_versions")),
        sa.UniqueConstraint("organization_id", "id", "kind", name=op.f("uq_document_versions_organization_id_id_kind")),
        sa.UniqueConstraint("organization_id", "document_id", "version_no",
                            name=op.f("uq_document_versions_organization_id_document_id_version_no")),
        sa.UniqueConstraint("bucket", "object_key", name=op.f("uq_document_versions_bucket_object_key")),
        sa.ForeignKeyConstraint(
            ("organization_id",), ("clientlaunch.organizations.id",),
            name=op.f("fk_document_versions_organization_id_organizations"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("organization_id", "document_id", "kind"),
            ("clientlaunch.documents.organization_id", "clientlaunch.documents.id", "clientlaunch.documents.kind"),
            name=op.f("fk_document_versions_organization_id_document_id_kind_documents"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.CheckConstraint("version_no > 0 AND byte_size > 0 AND (page_count IS NULL OR page_count > 0)", name=op.f("ck_document_versions_positive_counts")),
        sa.CheckConstraint("bucket ~ '[^[:space:]]' AND object_key ~ '[^[:space:]]'", name=op.f("ck_document_versions_object_identity_nonblank")),
        sa.CheckConstraint("sha256 COLLATE \"C\" ~ '^[0-9a-f]{64}$'", name=op.f("ck_document_versions_sha256_format")),
        sa.CheckConstraint("status IN ('uploaded', 'processing', 'parsed', 'indexed', 'failed')", name=op.f("ck_document_versions_status_valid")),
        sa.CheckConstraint("(status <> 'parsed' OR kind = 'sow') AND (status <> 'indexed' OR kind = 'knowledge')", name=op.f("ck_document_versions_status_kind")),
        sa.CheckConstraint("(status = 'processing') = (processing_token IS NOT NULL)", name=op.f("ck_document_versions_processing_token_required")),
        sa.CheckConstraint("(status = 'failed') = (error_code IS NOT NULL)", name=op.f("ck_document_versions_error_code_required")),
        sa.CheckConstraint("status NOT IN ('parsed', 'indexed') OR page_count IS NOT NULL", name=op.f("ck_document_versions_page_count_required")),
        sa.CheckConstraint("(kind = 'sow' AND embedding_model IS NULL AND embedding_dimensions IS NULL AND embedding_format IS NULL) OR (kind = 'knowledge' AND embedding_model IS NOT NULL AND embedding_model ~ '[^[:space:]]' AND embedding_dimensions IS NOT NULL AND embedding_dimensions = 768 AND embedding_format IS NOT NULL AND embedding_format ~ '[^[:space:]]')", name=op.f("ck_document_versions_embedding_profile")),
        sa.CheckConstraint("NOT is_active OR (kind = 'knowledge' AND status = 'indexed')", name=op.f("ck_document_versions_active_indexed")),
        schema="clientlaunch",
    )
    op.create_index("uq_document_versions_active", "document_versions", ["organization_id", "document_id"],
                    unique=True, postgresql_where=sa.text("is_active"), schema="clientlaunch")
    op.create_index(op.f("ix_document_versions_organization_id_status_updated_at_id"), "document_versions",
                    ["organization_id", "status", "updated_at", "id"], schema="clientlaunch")
    op.execute("GRANT SELECT ON TABLE clientlaunch.documents, clientlaunch.document_versions TO clientlaunch_runtime")


def downgrade() -> None:
    op.drop_table("document_versions", schema="clientlaunch")
    op.drop_table("documents", schema="clientlaunch")
