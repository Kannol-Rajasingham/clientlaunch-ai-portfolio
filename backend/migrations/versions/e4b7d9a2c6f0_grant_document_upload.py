"""Grant restricted document upload permissions.

Revision ID: e4b7d9a2c6f0
"""

from alembic import op

revision: str = "e4b7d9a2c6f0"
down_revision: str = "a6f4c8e2b9d1"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

DOCUMENT_INSERT = "INSERT (id, organization_id, kind, title, created_by)"
VERSION_INSERT = "INSERT (id, organization_id, document_id, kind, version_no, bucket, object_key, sha256, byte_size)"
VERSION_UPDATE = "UPDATE (status, processing_token, page_count, error_code, updated_at)"


def upgrade() -> None:
    op.execute(f"GRANT {DOCUMENT_INSERT} ON TABLE clientlaunch.documents TO clientlaunch_runtime")
    op.execute(f"GRANT {VERSION_INSERT}, {VERSION_UPDATE} ON TABLE clientlaunch.document_versions TO clientlaunch_runtime")


def downgrade() -> None:
    op.execute(f"REVOKE {VERSION_INSERT}, {VERSION_UPDATE} ON TABLE clientlaunch.document_versions FROM clientlaunch_runtime")
    op.execute(f"REVOKE {DOCUMENT_INSERT} ON TABLE clientlaunch.documents FROM clientlaunch_runtime")
