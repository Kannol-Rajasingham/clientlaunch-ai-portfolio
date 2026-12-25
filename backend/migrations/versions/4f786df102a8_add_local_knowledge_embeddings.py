"""Isolate local BGE vectors from historical 768-dimensional vectors."""

from alembic import op

revision = "4f786df102a8"
down_revision = "e31a9d4726bf"
branch_labels = None
depends_on = None

SOW = "kind = 'sow' AND embedding_model IS NULL AND embedding_dimensions IS NULL AND embedding_format IS NULL"
LEGACY = "embedding_dimensions = 768 AND embedding_model ~ '[^[:space:]]' AND embedding_format ~ '[^[:space:]]'"
BGE = ("embedding_dimensions = 384 AND embedding_model = 'BAAI/bge-small-en-v1.5' "
       "AND embedding_format = 'bge-cls-query-title-v1:5c38ec7c405ec4b44b94cc5a9bb96e735b38267a'")


def _profile(profile: str) -> None:
    op.execute("ALTER TABLE clientlaunch.document_versions DROP CONSTRAINT ck_document_versions_embedding_profile")
    op.execute(f"""
        ALTER TABLE clientlaunch.document_versions ADD CONSTRAINT ck_document_versions_embedding_profile
        CHECK (({SOW}) OR (kind = 'knowledge' AND embedding_model IS NOT NULL AND embedding_dimensions IS NOT NULL
            AND embedding_format IS NOT NULL AND ({profile})))
    """)


def upgrade() -> None:
    _profile(f"({LEGACY}) OR ({BGE})")
    op.execute("""
        ALTER TABLE clientlaunch.document_chunks
            ALTER COLUMN embedding DROP NOT NULL,
            ADD COLUMN embedding_bge extensions.vector(384),
            ADD CONSTRAINT ck_document_chunks_one_embedding CHECK ((embedding IS NULL) <> (embedding_bge IS NULL))
    """)
    op.execute("""
        CREATE FUNCTION clientlaunch.check_chunk_embedding_profile() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM clientlaunch.document_versions AS v
                WHERE (v.organization_id, v.id, v.kind) = (NEW.organization_id, NEW.document_version_id, NEW.kind)
                  AND v.embedding_dimensions = CASE WHEN NEW.embedding_bge IS NULL THEN 768 ELSE 384 END
            ) THEN
                RAISE EXCEPTION 'chunk vector does not match document embedding profile' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER check_chunk_embedding_profile BEFORE INSERT OR UPDATE OF
            embedding, embedding_bge, organization_id, document_version_id, kind ON clientlaunch.document_chunks
        FOR EACH ROW EXECUTE FUNCTION clientlaunch.check_chunk_embedding_profile()
    """)
    op.execute("REVOKE ALL ON FUNCTION clientlaunch.check_chunk_embedding_profile() FROM PUBLIC")
    op.execute("GRANT INSERT (embedding_bge) ON clientlaunch.document_chunks TO clientlaunch_runtime")


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM clientlaunch.document_versions WHERE embedding_dimensions = 384)
               OR EXISTS (SELECT 1 FROM clientlaunch.document_chunks WHERE embedding_bge IS NOT NULL) THEN
                RAISE EXCEPTION 'downgrade would invalidate retained knowledge versions';
            END IF;
        END $$
    """)
    op.execute("REVOKE INSERT (embedding_bge) ON clientlaunch.document_chunks FROM clientlaunch_runtime")
    op.execute("DROP TRIGGER check_chunk_embedding_profile ON clientlaunch.document_chunks")
    op.execute("DROP FUNCTION clientlaunch.check_chunk_embedding_profile()")
    op.execute("""
        ALTER TABLE clientlaunch.document_chunks DROP CONSTRAINT ck_document_chunks_one_embedding,
            DROP COLUMN embedding_bge, ALTER COLUMN embedding SET NOT NULL
    """)
    _profile(LEGACY)
