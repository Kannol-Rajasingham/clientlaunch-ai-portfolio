"""Create the six identity and resource tables.

Revision ID: 1b73a4e2c9d6
"""

from alembic import op
import sqlalchemy as sa

revision: str = "1b73a4e2c9d6"
down_revision: str | None = None
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.create_table(
        "organizations",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("time_zone", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_organizations")),
        sa.UniqueConstraint("slug", name=op.f("uq_organizations_slug")),
        sa.CheckConstraint("slug COLLATE \"C\" ~ '^[a-z0-9]+(-[a-z0-9]+)*$'", name=op.f("ck_organizations_slug_format")),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name=op.f("ck_organizations_name_nonblank")),
        sa.CheckConstraint("time_zone ~ '[^[:space:]]'", name=op.f("ck_organizations_time_zone_nonblank")),
        schema="clientlaunch",
    )
    op.create_table(
        "profiles",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("auth_user_id", sa.Uuid(), nullable=True),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), server_default=sa.text("'manager'"), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_profiles")),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["clientlaunch.organizations.id"],
            name=op.f("fk_profiles_organization_id_organizations"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.UniqueConstraint("auth_user_id", name=op.f("uq_profiles_auth_user_id")),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_profiles_organization_id_id")),
        sa.CheckConstraint("display_name ~ '[^[:space:]]'", name=op.f("ck_profiles_display_name_nonblank")),
        sa.CheckConstraint("role = 'manager'", name=op.f("ck_profiles_manager_role")),
        schema="clientlaunch",
    )
    op.create_index(
        op.f("ix_profiles_organization_id_is_active_id"), "profiles", ["organization_id", "is_active", "id"],
        schema="clientlaunch",
    )
    op.create_table(
        "clients",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("contact_name", sa.Text(), nullable=True),
        sa.Column("contact_email", sa.Text(), nullable=True),
        sa.Column("contact_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_clients")),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["clientlaunch.organizations.id"],
            name=op.f("fk_clients_organization_id_organizations"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_clients_organization_id_id")),
        sa.UniqueConstraint("organization_id", "code", name=op.f("uq_clients_organization_id_code")),
        sa.CheckConstraint("code ~ '[^[:space:]]'", name=op.f("ck_clients_code_nonblank")),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name=op.f("ck_clients_name_nonblank")),
        sa.CheckConstraint("contact_name IS NULL OR contact_name ~ '[^[:space:]]'", name=op.f("ck_clients_contact_name_nonblank")),
        sa.CheckConstraint("contact_email IS NULL OR contact_email ~ '[^[:space:]]'", name=op.f("ck_clients_contact_email_nonblank")),
        sa.CheckConstraint("(contact_name IS NULL) = (contact_email IS NULL)", name=op.f("ck_clients_contact_fields_paired")),
        sa.CheckConstraint(
            "contact_verified_at IS NULL OR contact_email IS NOT NULL", name=op.f("ck_clients_contact_verification_requires_email"),
        ),
        schema="clientlaunch",
    )
    op.create_index(
        op.f("ix_clients_organization_id_is_active_name_id"), "clients", ["organization_id", "is_active", "name", "id"],
        schema="clientlaunch",
    )
    op.create_table(
        "employees",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("weekly_capacity_minutes", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_employees")),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["clientlaunch.organizations.id"],
            name=op.f("fk_employees_organization_id_organizations"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_employees_organization_id_id")),
        sa.UniqueConstraint("organization_id", "code", name=op.f("uq_employees_organization_id_code")),
        sa.CheckConstraint("code ~ '[^[:space:]]'", name=op.f("ck_employees_code_nonblank")),
        sa.CheckConstraint("display_name ~ '[^[:space:]]'", name=op.f("ck_employees_display_name_nonblank")),
        sa.CheckConstraint("weekly_capacity_minutes BETWEEN 0 AND 2400", name=op.f("ck_employees_weekly_capacity_range")),
        schema="clientlaunch",
    )
    op.create_index(
        op.f("ix_employees_organization_id_is_active_display_name_id"), "employees",
        ["organization_id", "is_active", "display_name", "id"], schema="clientlaunch",
    )
    op.create_table(
        "skills",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_skills")),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["clientlaunch.organizations.id"],
            name=op.f("fk_skills_organization_id_organizations"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_skills_organization_id_id")),
        sa.UniqueConstraint("organization_id", "slug", name=op.f("uq_skills_organization_id_slug")),
        sa.CheckConstraint("slug COLLATE \"C\" ~ '^[a-z0-9]+(-[a-z0-9]+)*$'", name=op.f("ck_skills_slug_format")),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name=op.f("ck_skills_name_nonblank")),
        schema="clientlaunch",
    )
    op.create_table(
        "employee_skills",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("skill_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("organization_id", "employee_id", "skill_id", name=op.f("pk_employee_skills")),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["clientlaunch.organizations.id"],
            name=op.f("fk_employee_skills_organization_id_organizations"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "employee_id"], ["clientlaunch.employees.organization_id", "clientlaunch.employees.id"],
            name=op.f("fk_employee_skills_organization_id_employee_id_employees"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "skill_id"], ["clientlaunch.skills.organization_id", "clientlaunch.skills.id"],
            name=op.f("fk_employee_skills_organization_id_skill_id_skills"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        schema="clientlaunch",
    )
    op.create_index(
        op.f("ix_employee_skills_organization_id_skill_id_employee_id"), "employee_skills",
        ["organization_id", "skill_id", "employee_id"], schema="clientlaunch",
    )

    op.execute(
        "GRANT SELECT ON TABLE clientlaunch.organizations, clientlaunch.profiles, clientlaunch.clients, "
        "clientlaunch.employees, clientlaunch.skills, clientlaunch.employee_skills TO clientlaunch_runtime"
    )


def downgrade() -> None:
    op.drop_table("employee_skills", schema="clientlaunch")
    op.drop_table("skills", schema="clientlaunch")
    op.drop_table("employees", schema="clientlaunch")
    op.drop_table("clients", schema="clientlaunch")
    op.drop_table("profiles", schema="clientlaunch")
    op.drop_table("organizations", schema="clientlaunch")
