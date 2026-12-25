"""Relational history of approved staffed plans."""

from sqlalchemy import CheckConstraint, Column, Date, DateTime, ForeignKeyConstraint, Index, Integer, Table, Text, UniqueConstraint, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB

from app.db.base import BUSINESS_SCHEMA, Base


def fk(local: str, table: str, remote: str, *, name: str | None = None, use_alter: bool = False) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(local.split(), [f"{BUSINESS_SCHEMA}.{table}.{field}" for field in remote.split()],
                                name=name, use_alter=use_alter, onupdate="RESTRICT", ondelete="RESTRICT")


def identity():
    return Column("id", Uuid, primary_key=True, server_default=text("gen_random_uuid()"))


def required_uuid(name: str, *, key: bool = False):
    return Column(name, Uuid, nullable=False, primary_key=key)


def created():
    return Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()"))


approvals = Table(
    "approvals", Base.metadata,
    identity(), required_uuid("organization_id"), required_uuid("initiation_id"),
    Column("proposal_revision_id", Uuid), Column("email_draft_id", Uuid), required_uuid("actor_id"),
    Column("decision", Text, nullable=False), Column("note", Text), created(),
    fk("organization_id initiation_id proposal_revision_id", "proposal_revisions", "organization_id initiation_id id",
       name="fk_approvals_exact_proposal"),
    fk("organization_id initiation_id email_draft_id", "email_drafts", "organization_id initiation_id id",
       name="fk_approvals_exact_email", use_alter=True),
    fk("organization_id actor_id", "profiles", "organization_id id"),
    UniqueConstraint("organization_id", "proposal_revision_id"),
    UniqueConstraint("organization_id", "initiation_id", "id", "proposal_revision_id", "decision",
                     name="uq_approvals_execution_target"),
    UniqueConstraint("organization_id", "initiation_id", "id", "email_draft_id", "decision",
                     name="uq_approvals_email_execution_target"),
    CheckConstraint("(proposal_revision_id IS NOT NULL AND email_draft_id IS NULL AND decision IN ('approve','reject')) OR "
                    "(proposal_revision_id IS NULL AND email_draft_id IS NOT NULL AND decision IN ('approve','skip'))",
                    name="decision"),
    CheckConstraint("note IS NULL OR length(note) <= 500", name="note_length"),
    Index("ix_approvals_history", "organization_id", "initiation_id", "created_at", "id"),
    Index("uq_approvals_email", "organization_id", "email_draft_id", unique=True,
          postgresql_where=text("email_draft_id IS NOT NULL")),
)

projects = Table(
    "projects", Base.metadata,
    identity(), required_uuid("organization_id"), required_uuid("initiation_id"), required_uuid("client_id"),
    required_uuid("proposal_revision_id"), required_uuid("approval_id"),
    Column("approval_decision", Text, nullable=False, server_default=text("'approve'")),
    Column("name", Text, nullable=False), Column("start_date", Date, nullable=False),
    Column("deadline", Date, nullable=False), created(),
    UniqueConstraint("organization_id", "id"), UniqueConstraint("initiation_id"),
    UniqueConstraint("organization_id", "initiation_id", "id", name="uq_projects_initiation_identity"),
    fk("organization_id initiation_id client_id", "initiations", "organization_id id client_id",
       name="fk_projects_initiation_client"),
    fk("organization_id initiation_id approval_id proposal_revision_id approval_decision", "approvals",
       "organization_id initiation_id id proposal_revision_id decision", name="fk_projects_exact_approval"),
    CheckConstraint("approval_decision = 'approve'", name="approved"),
    CheckConstraint("name ~ '[^[:space:]]' AND start_date <= deadline", name="name_and_dates"),
    Index("ix_projects_latest", "organization_id", text("created_at DESC"), "id"),
    Index("ix_projects_client", "organization_id", "client_id"),
)

milestones = Table(
    "milestones", Base.metadata,
    identity(), required_uuid("organization_id"), required_uuid("project_id"),
    Column("local_key", Text, nullable=False), Column("title", Text, nullable=False),
    Column("due_date", Date, nullable=False), created(),
    UniqueConstraint("organization_id", "project_id", "id"),
    UniqueConstraint("organization_id", "project_id", "local_key"),
    fk("organization_id project_id", "projects", "organization_id id"),
    CheckConstraint("local_key ~ '[^[:space:]]' AND title ~ '[^[:space:]]'", name="labels"),
    Index("ix_milestones_schedule", "organization_id", "project_id", "due_date", "id"),
)

tasks = Table(
    "tasks", Base.metadata,
    identity(), required_uuid("organization_id"), required_uuid("project_id"), required_uuid("milestone_id"),
    Column("local_key", Text, nullable=False), Column("title", Text, nullable=False), Column("description", Text),
    Column("effort_minutes", Integer, nullable=False), Column("planned_start", Date, nullable=False),
    Column("planned_end", Date, nullable=False),
    Column("requirements", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("source_refs", JSONB, nullable=False, server_default=text("'[]'::jsonb")), created(),
    UniqueConstraint("organization_id", "project_id", "id"),
    UniqueConstraint("organization_id", "project_id", "local_key"),
    fk("organization_id project_id milestone_id", "milestones", "organization_id project_id id"),
    CheckConstraint("local_key ~ '[^[:space:]]' AND title ~ '[^[:space:]]'", name="labels"),
    CheckConstraint("effort_minutes > 0 AND planned_start <= planned_end", name="effort_and_dates"),
    CheckConstraint("jsonb_typeof(requirements) = 'array' AND jsonb_typeof(source_refs) = 'array'", name="evidence"),
    Index("ix_tasks_schedule", "organization_id", "project_id", "milestone_id", "planned_start", "id"),
)

task_dependencies = Table(
    "task_dependencies", Base.metadata,
    required_uuid("organization_id", key=True), required_uuid("project_id", key=True),
    required_uuid("task_id", key=True), required_uuid("prerequisite_task_id", key=True), created(),
    fk("organization_id project_id task_id", "tasks", "organization_id project_id id", name="fk_dependencies_task"),
    fk("organization_id project_id prerequisite_task_id", "tasks", "organization_id project_id id",
       name="fk_dependencies_prerequisite"),
    CheckConstraint("task_id <> prerequisite_task_id", name="no_self_reference"),
    Index("ix_dependencies_dependents", "organization_id", "project_id", "prerequisite_task_id", "task_id"),
)

task_assignments = Table(
    "task_assignments", Base.metadata,
    identity(), required_uuid("organization_id"), required_uuid("project_id"), required_uuid("task_id"),
    required_uuid("employee_id"), created(),
    UniqueConstraint("organization_id", "project_id", "task_id"),
    UniqueConstraint("organization_id", "id", "employee_id"),
    fk("organization_id project_id task_id", "tasks", "organization_id project_id id", name="fk_assignments_scoped_task"),
    fk("organization_id employee_id", "employees", "organization_id id"),
    Index("ix_assignments_employee", "organization_id", "employee_id", "project_id"),
)

capacity_reservations = Table(
    "capacity_reservations", Base.metadata,
    required_uuid("organization_id", key=True), required_uuid("assignment_id", key=True), required_uuid("employee_id"),
    Column("work_date", Date, primary_key=True), Column("minutes", Integer, nullable=False), created(),
    fk("organization_id assignment_id employee_id", "task_assignments", "organization_id id employee_id",
       name="fk_reservations_exact_assignment"),
    CheckConstraint("minutes BETWEEN 1 AND 480 AND EXTRACT(ISODOW FROM work_date) BETWEEN 1 AND 5", name="weekday_minutes"),
    Index("ix_reservations_employee_day", "organization_id", "employee_id", "work_date"),
)
