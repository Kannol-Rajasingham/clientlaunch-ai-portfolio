# ClientLaunch AI architecture

ClientLaunch AI is an authenticated contract-to-project workspace for a
delivery manager. The portfolio baseline is `fb42109`. The React/Vite frontend
uses Supabase Auth and calls FastAPI with a bearer token. The API derives the
manager and organization from the authenticated identity. PostgreSQL stores
workflow state, immutable contract and proposal revisions, project records, and
audit events. Signed PDFs and knowledge documents use private Supabase Storage.

## Workflow

| Stage | AI responsibility | Backend guarantee |
| --- | --- | --- |
| Contract Analysis | Extract scope, deliverables, dates, acceptance criteria, and questions from the selected PDF. | Bounded PDF parsing, physical page evidence, readiness checks, and explicit confirmation of the current revision. |
| Planning | Select knowledge searches and draft milestones, tasks, dependencies, estimates, and citations. | CPU BGE embeds the searches. pgvector ranks scoped indexed passages. The backend checks clause coverage, dependencies, dates, and canonical citation references before saving. |
| Allocation | Use scoped directory and availability results to suggest employee assignments. | A deterministic scheduler uses model suggestions as preferences and checks exact skills, actual remaining capacity, prerequisites, and timing. It tries roster candidates for tasks without a usable model pick. A manager can resolve remaining gaps manually. |
| Communication | Suggest presentation choices for onboarding and draft client messages. | The onboarding report can render directly from the committed project. Email review, exact draft approval, one-time dispatch claiming, and delivery reconciliation have their own audited controls. |

Groq GPT-OSS 120B handles generation. LangGraph organizes bounded model and
tool steps. FastAPI and SQLAlchemy own workflow claims and persisted proposals.
Provider results are treated as untrusted input. Application operations
validate returned references against the scoped data used for that run.
Request and pacing guards bound generation within each operation.

## Data and approval

- A corrected contract becomes a new immutable revision. Planning uses the
  exact confirmed revision. Unresolved contract inputs surface as blockers or
  questions, with the signed source available for review.
- Knowledge embeddings use the pinned 384-dimensional
  `BAAI/bge-small-en-v1.5` model through CPU ONNX Runtime. The hosted schema
  keeps older 768-dimensional vectors and citation identities. New
  compatible document versions publish through the knowledge workflow.
- Planning and Staffing save reviewable revisions. Project approval targets
  the exact current staffed proposal. The backend rechecks organization
  scope, source references, dependencies, and available capacity. One
  transaction records approval, the project, milestones, tasks, assignments,
  reservations, and the audit trail. A repeated approval cannot create a
  second project for the same initiation.
- Email is a separate workflow with an exact draft, controlled recipient,
  separate approval, and a claimed delivery attempt. A lost or uncertain
  response is reconciled using the saved state. The portfolio demo reads
  existing delivery history with Brevo disabled.

## Deployment boundary

The frontend is a static build. The backend serves FastAPI with one initial
worker and needs the pinned BGE assets available at runtime. Supabase holds
durable data outside the application filesystem. Backend settings contain
database, Storage, and generation credentials. Vite inputs contain the API
origin and public Supabase settings. A single-process runner and shared model
quota are deliberate limits of this portfolio release.

[Local setup and deployment configuration](../README.md)

[Saved Atlas walkthrough and release evidence](portfolio-release.md)

[Database design and permission boundaries](database-design.md)
