from datetime import date, datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger, Boolean, CHAR, CheckConstraint, Date, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer,
    SmallInteger, Text, UniqueConstraint, Uuid, text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import UserDefinedType

from app.db import communication_tables, project_tables  # noqa: F401 - register Core tables
from app.db.base import BUSINESS_SCHEMA, Base


class Organization(Base):
    __tablename__ = "organizations"
    __table_args__ = (
        UniqueConstraint("slug"),
        CheckConstraint("slug COLLATE \"C\" ~ '^[a-z0-9]+(-[a-z0-9]+)*$'", name="slug_format"),
        CheckConstraint("name ~ '[^[:space:]]'", name="name_nonblank"),
        CheckConstraint("time_zone ~ '[^[:space:]]'", name="time_zone_nonblank"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    slug: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    time_zone: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class Profile(Base):
    __tablename__ = "profiles"
    __table_args__ = (
        UniqueConstraint("auth_user_id"),
        UniqueConstraint("organization_id", "id"),
        CheckConstraint("display_name ~ '[^[:space:]]'", name="display_name_nonblank"),
        CheckConstraint("role = 'manager'", name="manager_role"),
        Index(None, "organization_id", "is_active", "id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    organization_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{BUSINESS_SCHEMA}.organizations.id", ondelete="RESTRICT", onupdate="RESTRICT"),
    )
    auth_user_id: Mapped[UUID | None] = mapped_column(Uuid)
    display_name: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text, server_default=text("'manager'"))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class Client(Base):
    __tablename__ = "clients"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "code"),
        CheckConstraint("code ~ '[^[:space:]]'", name="code_nonblank"),
        CheckConstraint("name ~ '[^[:space:]]'", name="name_nonblank"),
        CheckConstraint("contact_name IS NULL OR contact_name ~ '[^[:space:]]'", name="contact_name_nonblank"),
        CheckConstraint("contact_email IS NULL OR contact_email ~ '[^[:space:]]'", name="contact_email_nonblank"),
        CheckConstraint("(contact_name IS NULL) = (contact_email IS NULL)", name="contact_fields_paired"),
        CheckConstraint("contact_verified_at IS NULL OR contact_email IS NOT NULL", name="contact_verification_requires_email"),
        Index(None, "organization_id", "is_active", "name", "id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    organization_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{BUSINESS_SCHEMA}.organizations.id", ondelete="RESTRICT", onupdate="RESTRICT"),
    )
    code: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    contact_name: Mapped[str | None] = mapped_column(Text)
    contact_email: Mapped[str | None] = mapped_column(Text)
    contact_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class Employee(Base):
    __tablename__ = "employees"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "code"),
        CheckConstraint("code ~ '[^[:space:]]'", name="code_nonblank"),
        CheckConstraint("display_name ~ '[^[:space:]]'", name="display_name_nonblank"),
        CheckConstraint("weekly_capacity_minutes BETWEEN 0 AND 2400", name="weekly_capacity_range"),
        CheckConstraint("capacity_lock_guard", name="capacity_lock_guard"),
        Index(None, "organization_id", "is_active", "display_name", "id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    organization_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{BUSINESS_SCHEMA}.organizations.id", ondelete="RESTRICT", onupdate="RESTRICT"),
    )
    code: Mapped[str] = mapped_column(Text)
    display_name: Mapped[str] = mapped_column(Text)
    weekly_capacity_minutes: Mapped[int] = mapped_column(Integer)
    # Deferred so existing M2–M4 read paths can use their respective schema revisions.
    capacity_lock_guard: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), deferred=True)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class Skill(Base):
    __tablename__ = "skills"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "slug"),
        CheckConstraint("slug COLLATE \"C\" ~ '^[a-z0-9]+(-[a-z0-9]+)*$'", name="slug_format"),
        CheckConstraint("name ~ '[^[:space:]]'", name="name_nonblank"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    organization_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{BUSINESS_SCHEMA}.organizations.id", ondelete="RESTRICT", onupdate="RESTRICT"),
    )
    slug: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class EmployeeSkill(Base):
    __tablename__ = "employee_skills"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "employee_id"),
            (f"{BUSINESS_SCHEMA}.employees.organization_id", f"{BUSINESS_SCHEMA}.employees.id"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ("organization_id", "skill_id"),
            (f"{BUSINESS_SCHEMA}.skills.organization_id", f"{BUSINESS_SCHEMA}.skills.id"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        Index(None, "organization_id", "skill_id", "employee_id"),
    )

    organization_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{BUSINESS_SCHEMA}.organizations.id", ondelete="RESTRICT", onupdate="RESTRICT"),
        primary_key=True,
    )
    employee_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    skill_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "id", "kind"),
        ForeignKeyConstraint(
            ("organization_id", "created_by"),
            (f"{BUSINESS_SCHEMA}.profiles.organization_id", f"{BUSINESS_SCHEMA}.profiles.id"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        CheckConstraint("kind IN ('sow', 'knowledge')", name="kind_valid"),
        CheckConstraint("title ~ '[^[:space:]]'", name="title_nonblank"),
        Index("ix_documents_library", "organization_id", "kind", text("created_at DESC"), "id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    organization_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{BUSINESS_SCHEMA}.organizations.id", ondelete="RESTRICT", onupdate="RESTRICT"),
    )
    kind: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    created_by: Mapped[UUID] = mapped_column(Uuid)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class DocumentVersion(Base):
    __tablename__ = "document_versions"
    __table_args__ = (
        UniqueConstraint("organization_id", "id", "kind"),
        UniqueConstraint("organization_id", "document_id", "version_no"),
        UniqueConstraint("bucket", "object_key"),
        ForeignKeyConstraint(
            ("organization_id", "document_id", "kind"),
            (f"{BUSINESS_SCHEMA}.documents.organization_id", f"{BUSINESS_SCHEMA}.documents.id",
             f"{BUSINESS_SCHEMA}.documents.kind"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        CheckConstraint("version_no > 0 AND byte_size > 0 AND (page_count IS NULL OR page_count > 0)", name="positive_counts"),
        CheckConstraint("bucket ~ '[^[:space:]]' AND object_key ~ '[^[:space:]]'", name="object_identity_nonblank"),
        CheckConstraint("sha256 COLLATE \"C\" ~ '^[0-9a-f]{64}$'", name="sha256_format"),
        CheckConstraint("status IN ('uploaded', 'processing', 'parsed', 'indexed', 'failed')", name="status_valid"),
        CheckConstraint("(status <> 'parsed' OR kind = 'sow') AND (status <> 'indexed' OR kind = 'knowledge')", name="status_kind"),
        CheckConstraint("(status = 'processing') = (processing_token IS NOT NULL)", name="processing_token_required"),
        CheckConstraint("(status = 'failed') = (error_code IS NOT NULL)", name="error_code_required"),
        CheckConstraint("status NOT IN ('parsed', 'indexed') OR page_count IS NOT NULL", name="page_count_required"),
        CheckConstraint(
            "(kind = 'sow' AND embedding_model IS NULL AND embedding_dimensions IS NULL AND embedding_format IS NULL) "
            "OR (kind = 'knowledge' AND embedding_model IS NOT NULL AND embedding_dimensions IS NOT NULL "
            "AND embedding_format IS NOT NULL AND ((embedding_dimensions = 768 AND embedding_model ~ '[^[:space:]]' "
            "AND embedding_format ~ '[^[:space:]]') OR (embedding_dimensions = 384 "
            "AND embedding_model = 'BAAI/bge-small-en-v1.5' "
            "AND embedding_format = 'bge-cls-query-title-v1:5c38ec7c405ec4b44b94cc5a9bb96e735b38267a')))",
            name="embedding_profile",
        ),
        CheckConstraint("NOT is_active OR (kind = 'knowledge' AND status = 'indexed')", name="active_indexed"),
        Index("uq_document_versions_active", "organization_id", "document_id", unique=True,
              postgresql_where=text("is_active")),
        Index(None, "organization_id", "status", "updated_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    organization_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{BUSINESS_SCHEMA}.organizations.id", ondelete="RESTRICT", onupdate="RESTRICT"),
    )
    document_id: Mapped[UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(Text)
    version_no: Mapped[int] = mapped_column(Integer)
    bucket: Mapped[str] = mapped_column(Text)
    object_key: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(CHAR(64))
    byte_size: Mapped[int] = mapped_column(BigInteger)
    page_count: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text, server_default=text("'uploaded'"))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    embedding_model: Mapped[str | None] = mapped_column(Text)
    embedding_dimensions: Mapped[int | None] = mapped_column(SmallInteger)
    embedding_format: Mapped[str | None] = mapped_column(Text)
    processing_token: Mapped[UUID | None] = mapped_column(Uuid)
    error_code: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class Initiation(Base):
    __tablename__ = "initiations"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "id", "client_id"),
        UniqueConstraint("thread_id"),
        ForeignKeyConstraint(
            ("organization_id", "client_id"),
            (f"{BUSINESS_SCHEMA}.clients.organization_id", f"{BUSINESS_SCHEMA}.clients.id"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ("organization_id", "created_by"),
            (f"{BUSINESS_SCHEMA}.profiles.organization_id", f"{BUSINESS_SCHEMA}.profiles.id"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ("organization_id", "sow_version_id", "sow_kind"),
            (f"{BUSINESS_SCHEMA}.document_versions.organization_id", f"{BUSINESS_SCHEMA}.document_versions.id",
             f"{BUSINESS_SCHEMA}.document_versions.kind"),
            name="fk_initiations_sow_version", ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        CheckConstraint("sow_kind = 'sow'", name="sow_kind"),
        CheckConstraint("requested_start IS NULL OR requested_deadline IS NULL OR requested_start <= requested_deadline",
                        name="requested_dates_ordered"),
        CheckConstraint("advance_attempts >= 0", name="advance_attempts_nonnegative"),
        CheckConstraint("repair_rounds BETWEEN 0 AND 2", name="repair_rounds_range"),
        CheckConstraint("workflow_status IN ('draft', 'ready', 'running', 'waiting', 'failed', 'rejected', "
                        "'cancelled', 'completed')", name="workflow_status_valid"),
        CheckConstraint("stage IN ('contract', 'clarification', 'planning', 'staffing', 'validation', "
                        "'proposal_review', 'project_commit', 'communication', 'done')", name="stage_valid"),
        CheckConstraint("pending_action IN ('contract_review', 'clarification', 'proposal_review', 'email_review')",
                        name="pending_action_valid"),
        CheckConstraint("(workflow_status = 'waiting') = (pending_action IS NOT NULL)", name="pending_action_required"),
        CheckConstraint("pending_action <> 'contract_review' OR stage = 'contract'", name="contract_review_stage"),
        CheckConstraint(
            "(workflow_status = 'running' AND advance_id IS NOT NULL AND advance_started_at IS NOT NULL) OR "
            "(workflow_status <> 'running' AND advance_id IS NULL AND advance_started_at IS NULL)",
            name="advance_claim_consistent",
        ),
        Index("uq_initiations_single_running", "workflow_status", unique=True,
              postgresql_where=text("workflow_status = 'running'")),
        Index("ix_initiations_status_updated", "organization_id", "workflow_status", text("updated_at DESC"), "id"),
        Index(None, "organization_id", "client_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    organization_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{BUSINESS_SCHEMA}.organizations.id", ondelete="RESTRICT", onupdate="RESTRICT"),
    )
    client_id: Mapped[UUID] = mapped_column(Uuid)
    sow_version_id: Mapped[UUID] = mapped_column(Uuid)
    sow_kind: Mapped[str] = mapped_column(Text, server_default=text("'sow'"))
    created_by: Mapped[UUID] = mapped_column(Uuid)
    thread_id: Mapped[UUID] = mapped_column(Uuid, server_default=text("gen_random_uuid()"))
    workflow_status: Mapped[str] = mapped_column(Text, server_default=text("'draft'"))
    stage: Mapped[str] = mapped_column(Text, server_default=text("'contract'"))
    pending_action: Mapped[str | None] = mapped_column(Text)
    requested_start: Mapped[date | None] = mapped_column(Date)
    requested_deadline: Mapped[date | None] = mapped_column(Date)
    advance_attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    repair_rounds: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    advance_id: Mapped[UUID | None] = mapped_column(Uuid)
    advance_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class ContractRevision(Base):
    __tablename__ = "contract_revisions"
    __table_args__ = (
        UniqueConstraint("organization_id", "initiation_id", "id"),
        UniqueConstraint("organization_id", "initiation_id", "revision_no"),
        ForeignKeyConstraint(
            ("organization_id", "initiation_id"),
            (f"{BUSINESS_SCHEMA}.initiations.organization_id", f"{BUSINESS_SCHEMA}.initiations.id"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ("organization_id", "created_by"),
            (f"{BUSINESS_SCHEMA}.profiles.organization_id", f"{BUSINESS_SCHEMA}.profiles.id"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        CheckConstraint("revision_no > 0 AND schema_version > 0", name="positive_versions"),
        CheckConstraint("jsonb_typeof(facts) = 'object' AND jsonb_typeof(evidence) = 'object'", name="payload_objects"),
        CheckConstraint("source IN ('extraction', 'clarification', 'manager_edit')", name="source_valid"),
        CheckConstraint("(source = 'extraction') = (created_by IS NULL)", name="source_creator_consistent"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    organization_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{BUSINESS_SCHEMA}.organizations.id", ondelete="RESTRICT", onupdate="RESTRICT"),
    )
    initiation_id: Mapped[UUID] = mapped_column(Uuid)
    revision_no: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[int] = mapped_column(SmallInteger)
    facts: Mapped[dict[str, object]] = mapped_column(JSONB)
    evidence: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_by: Mapped[UUID | None] = mapped_column(Uuid)
    source: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "initiation_id"),
            (f"{BUSINESS_SCHEMA}.initiations.organization_id", f"{BUSINESS_SCHEMA}.initiations.id"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ("organization_id", "actor_profile_id"),
            (f"{BUSINESS_SCHEMA}.profiles.organization_id", f"{BUSINESS_SCHEMA}.profiles.id"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        CheckConstraint("actor_kind IN ('manager', 'system')", name="actor_kind_valid"),
        CheckConstraint("(actor_kind = 'manager') = (actor_profile_id IS NOT NULL)", name="actor_profile_consistent"),
        CheckConstraint("(object_type IS NULL) = (object_id IS NULL)", name="object_fields_paired"),
        CheckConstraint("event_type ~ '[^[:space:]]' AND result ~ '[^[:space:]]'", name="event_result_nonblank"),
        CheckConstraint("object_type IS NULL OR object_type ~ '[^[:space:]]'", name="object_type_nonblank"),
        CheckConstraint("jsonb_typeof(details) = 'object'", name="details_object"),
        Index(None, "organization_id", "initiation_id", "created_at", "id"),
        Index(None, "organization_id", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    organization_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{BUSINESS_SCHEMA}.organizations.id", ondelete="RESTRICT", onupdate="RESTRICT"),
    )
    initiation_id: Mapped[UUID | None] = mapped_column(Uuid)
    actor_kind: Mapped[str] = mapped_column(Text)
    actor_profile_id: Mapped[UUID | None] = mapped_column(Uuid)
    event_type: Mapped[str] = mapped_column(Text)
    object_type: Mapped[str | None] = mapped_column(Text)
    object_id: Mapped[UUID | None] = mapped_column(Uuid)
    result: Mapped[str] = mapped_column(Text)
    details: Mapped[dict[str, object]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class Vector768(UserDefinedType):
    cache_ok = True

    def get_col_spec(self, **_kwargs) -> str:
        return "extensions.vector(768)"


class Vector384(UserDefinedType):
    cache_ok = True

    def get_col_spec(self, **_kwargs) -> str:
        return "extensions.vector(384)"


class DocumentChunk(Base):
    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint("organization_id", "document_version_id", "ordinal"),
        ForeignKeyConstraint(
            ("organization_id", "document_version_id", "kind"),
            (f"{BUSINESS_SCHEMA}.document_versions.organization_id", f"{BUSINESS_SCHEMA}.document_versions.id",
             f"{BUSINESS_SCHEMA}.document_versions.kind"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        CheckConstraint("kind = 'knowledge'", name="knowledge_only"),
        CheckConstraint("ordinal > 0 AND page_start > 0 AND page_end >= page_start", name="ordered_location"),
        CheckConstraint("chunk_text ~ '[^[:space:]]' AND (section IS NULL OR section ~ '[^[:space:]]')",
                        name="nonblank_content"),
        CheckConstraint("(embedding IS NULL) <> (embedding_bge IS NULL)", name="one_embedding"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    organization_id: Mapped[UUID] = mapped_column(Uuid)
    document_version_id: Mapped[UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(Text, server_default=text("'knowledge'"))
    ordinal: Mapped[int] = mapped_column(Integer)
    page_start: Mapped[int] = mapped_column(Integer)
    page_end: Mapped[int] = mapped_column(Integer)
    section: Mapped[str | None] = mapped_column(Text)
    chunk_text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[str | None] = mapped_column(Vector768())
    embedding_bge: Mapped[str | None] = mapped_column(Vector384())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class ProposalRevision(Base):
    __tablename__ = "proposal_revisions"
    __table_args__ = (
        UniqueConstraint("organization_id", "initiation_id", "id"),
        UniqueConstraint("organization_id", "initiation_id", "revision_no"),
        ForeignKeyConstraint(
            ("organization_id", "initiation_id", "contract_revision_id"),
            (f"{BUSINESS_SCHEMA}.contract_revisions.organization_id", f"{BUSINESS_SCHEMA}.contract_revisions.initiation_id",
             f"{BUSINESS_SCHEMA}.contract_revisions.id"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ("organization_id", "created_by"),
            (f"{BUSINESS_SCHEMA}.profiles.organization_id", f"{BUSINESS_SCHEMA}.profiles.id"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        CheckConstraint("revision_no > 0 AND schema_version > 0", name="positive_versions"),
        CheckConstraint("jsonb_typeof(plan) = 'object' AND jsonb_typeof(validation_report) = 'object'",
                        name="payload_objects"),
        CheckConstraint("validation_status IN ('valid', 'invalid')", name="validation_status_valid"),
        CheckConstraint("source IN ('initial', 'repair', 'manager_edit')", name="source_valid"),
        CheckConstraint("source <> 'manager_edit' OR created_by IS NOT NULL", name="manager_edit_actor"),
        Index("ix_proposal_revisions_contract", "organization_id", "initiation_id", "contract_revision_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    organization_id: Mapped[UUID] = mapped_column(Uuid)
    initiation_id: Mapped[UUID] = mapped_column(Uuid)
    contract_revision_id: Mapped[UUID] = mapped_column(Uuid)
    revision_no: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[int] = mapped_column(SmallInteger)
    plan: Mapped[dict[str, object]] = mapped_column(JSONB)
    validation_report: Mapped[dict[str, object]] = mapped_column(JSONB)
    validation_status: Mapped[str] = mapped_column(Text)
    created_by: Mapped[UUID | None] = mapped_column(Uuid)
    source: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
