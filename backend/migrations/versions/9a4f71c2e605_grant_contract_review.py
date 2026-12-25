"""Grant the two additional columns required for manager contract review."""

from alembic import op

revision: str = "9a4f71c2e605"
down_revision: str = "d6e2b4a8f731"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("GRANT INSERT (created_by) ON TABLE clientlaunch.contract_revisions TO clientlaunch_runtime")
    op.execute("GRANT UPDATE (stage) ON TABLE clientlaunch.initiations TO clientlaunch_runtime")


def downgrade() -> None:
    op.execute("REVOKE UPDATE (stage) ON TABLE clientlaunch.initiations FROM clientlaunch_runtime")
    op.execute("REVOKE INSERT (created_by) ON TABLE clientlaunch.contract_revisions FROM clientlaunch_runtime")
