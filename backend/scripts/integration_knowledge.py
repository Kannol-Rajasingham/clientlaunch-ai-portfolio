"""Re-index the exact synthetic corpus via authenticated knowledge operations."""

from hashlib import sha256
from uuid import UUID

from app.db.knowledge_records import INDEX_ERRORS, PROFILE
from app.document_processing import upload_identity
from backend.scripts import verify_m4 as m4
from backend.scripts.synthetic_knowledge import CORPUS, knowledge_pdf


_NONCE_SCOPE = UUID("da73c8e6-7c91-4eb3-90da-fe56ae27fbe1")


def _upload_key(document_id: UUID, digest: str) -> UUID:
    # Preserve the upload identity across runs while using the endpoint's required UUIDv4 format.
    scope = f"{document_id}:{digest}:{PROFILE[2]}".encode("ascii")
    return UUID(bytes=sha256(_NONCE_SCOPE.bytes + scope).digest()[:16], version=4)


def verify_schema(db):
    m4._require_runtime_grants(db, "document_chunks", m4.BGE_CHUNK_GRANTS,
                               "BGE chunk grants differ from the approved migration.")
    row = db.execute("""
        SELECT format_type(a.atttypid,a.atttypmod), a.attnotnull,
               EXISTS (SELECT FROM pg_constraint WHERE conrelid=a.attrelid AND convalidated
                       AND conname='ck_document_chunks_one_embedding'),
               EXISTS (SELECT FROM pg_trigger WHERE tgrelid=a.attrelid AND NOT tgisinternal AND tgenabled='O'
                       AND tgname='check_chunk_embedding_profile')
        FROM pg_attribute a WHERE a.attrelid='clientlaunch.document_chunks'::regclass
          AND a.attname='embedding_bge' AND NOT a.attisdropped
    """).fetchone()
    m4.require(row in {("extensions.vector(384)", False, True, True), ("vector(384)", False, True, True)},
               "The BGE vector column or its profile guards differ.")


def current_index(db, atlas, source):
    historical = source["versions"]
    rows = db.execute("""
        SELECT v.id::text,v.document_id::text,v.object_key,v.sha256,old.id::text
        FROM clientlaunch.document_versions v JOIN clientlaunch.document_versions old
          ON (v.organization_id,v.document_id,v.kind,v.sha256)=(old.organization_id,old.document_id,old.kind,old.sha256)
        WHERE old.id=ANY(%s::uuid[]) AND v.version_no=2 AND v.is_active AND v.status='indexed'
          AND (v.embedding_model,v.embedding_dimensions,v.embedding_format)=(%s,%s,%s)
    """, (list(map(UUID, historical)), *PROFILE)).fetchall()
    m4.require(len(rows) == 8 and {row[4] for row in rows} == historical.keys(),
               "Complete the eight BGE publications before qualification.")
    versions = {row[0]: list(row[1:4]) for row in rows}
    passages = m4._checked_corpus(db, atlas, versions, profile=PROFILE, version_no=2, check_audit=False)
    return versions, passages


async def reindex(http, db, atlas, source, manager):
    historical = source["versions"]
    m4._checked_corpus(db, atlas, historical, historical=True, check_audit=False)
    sources = {values[2]: (old, UUID(values[0])) for old, values in historical.items()}
    for key in CORPUS:
        pdf = knowledge_pdf(key)
        digest = sha256(pdf).hexdigest()
        old, doc = sources[digest]
        nonce = _upload_key(doc, digest)
        identity = upload_identity(manager, nonce, doc, None, pdf, knowledge=True).object.version_id
        route = f"{m4.KNOWLEDGE}/{doc}"
        detail = (await m4._request(http, "GET", route)).json()
        active = detail["active_id"]
        existing = {item["id"]: item for item in detail["items"]}
        m4.require(not detail["has_more"] and old in existing
                   and existing.keys() <= {old, str(identity)} and active in {old, str(identity)},
                   "The reviewed knowledge document has an unexpected version. Inspect before continuing.")
        if str(identity) not in existing:
            payload = (await m4._request(http, "POST", f"{route}/versions", (200, 201),
                                         headers={"Idempotency-Key": str(nonce)},
                                         files={"file": ("knowledge.pdf", pdf, "application/pdf")},
                                         operation="Link synthetic BGE version")).json()
            version = payload["version"]
        else:
            version = existing[str(identity)]
        m4.require(version["id"] == str(identity) and version["version_no"] == 2,
                   "The BGE upload returned a different version.")
        if active == str(identity):
            m4.require(version["status"] == "indexed", "The active BGE version is not indexed.")
            continue
        m4.require(version["status"] != "processing" or version["recovery_available"],
                   "BGE index is still claimed (knowledge_index_busy). Inspect and wait for recovery eligibility.")
        result = (await m4._request(http, "POST", f"{route}/versions/{identity}/index", json={
            "observed_at": version["updated_at"], "expected_active_id": old, "recover": version["recovery_available"],
        }, operation="Publish synthetic BGE index")).json()
        if result["status"] == "failed":
            code = result.get("error_code")
            cause = code if isinstance(code, str) and code in INDEX_ERRORS else "processing_failed"
            raise m4.ManagerError(f"BGE index failed ({cause}). Inspect the failed version before continuing.")
        m4.require(result["status"] == "indexed" and result["is_active"] and result["page_count"] == 2,
                   "The BGE index response did not confirm publication. Inspect before continuing.")
    return current_index(db, atlas, source)
