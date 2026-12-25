"""Add exact proposal approvals and committed project capacity history."""

from alembic import op

revision = "c7d2916ae4f0"
down_revision = "b8e4c2a671d0"
branch_labels = None
depends_on = None

_TABLES = ("approvals", "projects", "milestones", "tasks", "task_dependencies", "task_assignments", "capacity_reservations")
_DDL = (
    """
    CREATE TABLE clientlaunch.approvals (
        id UUID DEFAULT gen_random_uuid() NOT NULL,
        organization_id UUID NOT NULL,
        initiation_id UUID NOT NULL,
        proposal_revision_id UUID NOT NULL,
        actor_id UUID NOT NULL,
        decision TEXT NOT NULL,
        note TEXT,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_approvals PRIMARY KEY (id),
        CONSTRAINT fk_approvals_exact_proposal FOREIGN KEY(organization_id, initiation_id, proposal_revision_id) REFERENCES clientlaunch.proposal_revisions (organization_id, initiation_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        CONSTRAINT fk_approvals_organization_id_actor_id_profiles FOREIGN KEY(organization_id, actor_id) REFERENCES clientlaunch.profiles (organization_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        CONSTRAINT uq_approvals_organization_id_proposal_revision_id UNIQUE (organization_id, proposal_revision_id),
        CONSTRAINT uq_approvals_execution_target UNIQUE (organization_id, initiation_id, id, proposal_revision_id, decision),
        CONSTRAINT ck_approvals_decision CHECK (decision IN ('approve', 'reject')),
        CONSTRAINT ck_approvals_note_length CHECK (note IS NULL OR length(note) <= 500)
    )
    """,
    """
    CREATE INDEX ix_approvals_history ON clientlaunch.approvals (organization_id, initiation_id, created_at, id)
    """,
    """
    CREATE TABLE clientlaunch.projects (
        id UUID DEFAULT gen_random_uuid() NOT NULL,
        organization_id UUID NOT NULL,
        initiation_id UUID NOT NULL,
        client_id UUID NOT NULL,
        proposal_revision_id UUID NOT NULL,
        approval_id UUID NOT NULL,
        approval_decision TEXT DEFAULT 'approve' NOT NULL,
        name TEXT NOT NULL,
        start_date DATE NOT NULL,
        deadline DATE NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_projects PRIMARY KEY (id),
        CONSTRAINT uq_projects_organization_id_id UNIQUE (organization_id, id),
        CONSTRAINT uq_projects_initiation_id UNIQUE (initiation_id),
        CONSTRAINT fk_projects_initiation_client FOREIGN KEY(organization_id, initiation_id, client_id) REFERENCES clientlaunch.initiations (organization_id, id, client_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        CONSTRAINT fk_projects_exact_approval FOREIGN KEY(organization_id, initiation_id, approval_id, proposal_revision_id, approval_decision) REFERENCES clientlaunch.approvals (organization_id, initiation_id, id, proposal_revision_id, decision) ON DELETE RESTRICT ON UPDATE RESTRICT,
        CONSTRAINT ck_projects_approved CHECK (approval_decision = 'approve'),
        CONSTRAINT ck_projects_name_and_dates CHECK (name ~ '[^[:space:]]' AND start_date <= deadline)
    )
    """,
    """
    CREATE INDEX ix_projects_client ON clientlaunch.projects (organization_id, client_id)
    """,
    """
    CREATE INDEX ix_projects_latest ON clientlaunch.projects (organization_id, created_at DESC, id)
    """,
    """
    CREATE TABLE clientlaunch.milestones (
        id UUID DEFAULT gen_random_uuid() NOT NULL,
        organization_id UUID NOT NULL,
        project_id UUID NOT NULL,
        local_key TEXT NOT NULL,
        title TEXT NOT NULL,
        due_date DATE NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_milestones PRIMARY KEY (id),
        CONSTRAINT uq_milestones_organization_id_project_id_id UNIQUE (organization_id, project_id, id),
        CONSTRAINT uq_milestones_organization_id_project_id_local_key UNIQUE (organization_id, project_id, local_key),
        CONSTRAINT fk_milestones_organization_id_project_id_projects FOREIGN KEY(organization_id, project_id) REFERENCES clientlaunch.projects (organization_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        CONSTRAINT ck_milestones_labels CHECK (local_key ~ '[^[:space:]]' AND title ~ '[^[:space:]]')
    )
    """,
    """
    CREATE INDEX ix_milestones_schedule ON clientlaunch.milestones (organization_id, project_id, due_date, id)
    """,
    """
    CREATE TABLE clientlaunch.tasks (
        id UUID DEFAULT gen_random_uuid() NOT NULL,
        organization_id UUID NOT NULL,
        project_id UUID NOT NULL,
        milestone_id UUID NOT NULL,
        local_key TEXT NOT NULL,
        title TEXT NOT NULL,
        description TEXT,
        effort_minutes INTEGER NOT NULL,
        planned_start DATE NOT NULL,
        planned_end DATE NOT NULL,
        requirements JSONB DEFAULT '[]'::jsonb NOT NULL,
        source_refs JSONB DEFAULT '[]'::jsonb NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_tasks PRIMARY KEY (id),
        CONSTRAINT uq_tasks_organization_id_project_id_id UNIQUE (organization_id, project_id, id),
        CONSTRAINT uq_tasks_organization_id_project_id_local_key UNIQUE (organization_id, project_id, local_key),
        CONSTRAINT fk_tasks_organization_id_project_id_milestone_id_milestones FOREIGN KEY(organization_id, project_id, milestone_id) REFERENCES clientlaunch.milestones (organization_id, project_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        CONSTRAINT ck_tasks_labels CHECK (local_key ~ '[^[:space:]]' AND title ~ '[^[:space:]]'),
        CONSTRAINT ck_tasks_effort_and_dates CHECK (effort_minutes > 0 AND planned_start <= planned_end),
        CONSTRAINT ck_tasks_evidence CHECK (jsonb_typeof(requirements) = 'array' AND jsonb_typeof(source_refs) = 'array')
    )
    """,
    """
    CREATE INDEX ix_tasks_schedule ON clientlaunch.tasks (organization_id, project_id, milestone_id, planned_start, id)
    """,
    """
    CREATE TABLE clientlaunch.task_dependencies (
        organization_id UUID NOT NULL,
        project_id UUID NOT NULL,
        task_id UUID NOT NULL,
        prerequisite_task_id UUID NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_task_dependencies PRIMARY KEY (organization_id, project_id, task_id, prerequisite_task_id),
        CONSTRAINT fk_dependencies_task FOREIGN KEY(organization_id, project_id, task_id) REFERENCES clientlaunch.tasks (organization_id, project_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        CONSTRAINT fk_dependencies_prerequisite FOREIGN KEY(organization_id, project_id, prerequisite_task_id) REFERENCES clientlaunch.tasks (organization_id, project_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        CONSTRAINT ck_task_dependencies_no_self_reference CHECK (task_id <> prerequisite_task_id)
    )
    """,
    """
    CREATE INDEX ix_dependencies_dependents ON clientlaunch.task_dependencies (organization_id, project_id, prerequisite_task_id, task_id)
    """,
    """
    CREATE TABLE clientlaunch.task_assignments (
        id UUID DEFAULT gen_random_uuid() NOT NULL,
        organization_id UUID NOT NULL,
        project_id UUID NOT NULL,
        task_id UUID NOT NULL,
        employee_id UUID NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_task_assignments PRIMARY KEY (id),
        CONSTRAINT uq_task_assignments_organization_id_project_id_task_id UNIQUE (organization_id, project_id, task_id),
        CONSTRAINT uq_task_assignments_organization_id_id_employee_id UNIQUE (organization_id, id, employee_id),
        CONSTRAINT fk_assignments_scoped_task FOREIGN KEY(organization_id, project_id, task_id) REFERENCES clientlaunch.tasks (organization_id, project_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        CONSTRAINT fk_task_assignments_organization_id_employee_id_employees FOREIGN KEY(organization_id, employee_id) REFERENCES clientlaunch.employees (organization_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT
    )
    """,
    """
    CREATE INDEX ix_assignments_employee ON clientlaunch.task_assignments (organization_id, employee_id, project_id)
    """,
    """
    CREATE TABLE clientlaunch.capacity_reservations (
        organization_id UUID NOT NULL,
        assignment_id UUID NOT NULL,
        employee_id UUID NOT NULL,
        work_date DATE NOT NULL,
        minutes INTEGER NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_capacity_reservations PRIMARY KEY (organization_id, assignment_id, work_date),
        CONSTRAINT fk_reservations_exact_assignment FOREIGN KEY(organization_id, assignment_id, employee_id) REFERENCES clientlaunch.task_assignments (organization_id, id, employee_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        CONSTRAINT ck_capacity_reservations_weekday_minutes CHECK (minutes BETWEEN 1 AND 480 AND EXTRACT(ISODOW FROM work_date) BETWEEN 1 AND 5)
    )
    """,
    """
    CREATE INDEX ix_reservations_employee_day ON clientlaunch.capacity_reservations (organization_id, employee_id, work_date)
    """,
)

_INSERTS = (
    "approvals (id, organization_id, initiation_id, proposal_revision_id, actor_id, decision, note)",
    "projects (id, organization_id, initiation_id, client_id, proposal_revision_id, approval_id, name, start_date, deadline)",
    "milestones (id, organization_id, project_id, local_key, title, due_date)",
    "tasks (id, organization_id, project_id, milestone_id, local_key, title, description, effort_minutes, planned_start, planned_end, requirements, source_refs)",
    "task_dependencies (organization_id, project_id, task_id, prerequisite_task_id)",
    "task_assignments (id, organization_id, project_id, task_id, employee_id)",
    "capacity_reservations (organization_id, assignment_id, employee_id, work_date, minutes)",
)


def upgrade() -> None:
    op.execute("ALTER TABLE clientlaunch.employees ADD COLUMN capacity_lock_guard boolean NOT NULL DEFAULT true, "
               "ADD CONSTRAINT ck_employees_capacity_lock_guard CHECK (capacity_lock_guard)")
    for statement in _DDL:
        op.execute(statement)
    for table in _TABLES:
        op.execute(f"GRANT SELECT ON TABLE clientlaunch.{table} TO clientlaunch_runtime")
    for statement in _INSERTS:
        table, columns = statement.split(" ", 1)
        op.execute(f"GRANT INSERT {columns} ON TABLE clientlaunch.{table} TO clientlaunch_runtime")
    op.execute("GRANT UPDATE (capacity_lock_guard) ON TABLE clientlaunch.employees TO clientlaunch_runtime")


def downgrade() -> None:
    op.execute("REVOKE UPDATE (capacity_lock_guard) ON TABLE clientlaunch.employees FROM clientlaunch_runtime")
    for table in reversed(_TABLES):
        op.drop_table(table, schema="clientlaunch")
    op.drop_column("employees", "capacity_lock_guard", schema="clientlaunch")
