# ClientLaunch AI

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

ClientLaunch AI helps delivery managers turn signed statements of work into approved, staffed projects. It extracts contract obligations with page evidence, drafts a plan grounded in company knowledge, checks team capacity, and creates the project after a manager approves the exact staffed revision. The demo uses a fictional consultancy and synthetic contracts.

## Repository context

This repository is the official, sanitized public portfolio release of ClientLaunch AI. The original private development repository preserves the complete incremental development history. I can walk through the engineering process and original history during technical interviews on request.

[Live workspace](https://clientlaunch-ai-web.onrender.com) · [Backend health](https://clientlaunch-ai.onrender.com/api/v1/health) · [Architecture](docs/architecture.md) · [Demo walkthrough and deployment](docs/portfolio-release.md)

The hosted demonstration is access-controlled and uses synthetic data. It is not intended for unrestricted public inputs. An authorized manager account is required. The health endpoint is public. [Security and dependency advisories](SECURITY.md)

[Watch the silent Atlas walkthrough (1:57, MP4)](docs/demo/clientlaunch-ai-demo.mp4)

## Atlas project timeline

[![Committed Atlas timeline with three milestones, five scheduled tasks, assignees, and the project deadline](docs/screenshots/showcase/atlas-timeline.png)](docs/screenshots/showcase/atlas-timeline.png)

The committed Atlas plan schedules five tasks across four demo employees. The Gantt chart marks scheduled milestone completions and the May 17 deadline on record.

## What it does

| Stage | Manager workflow |
| --- | --- |
| Contract review | Upload a text-based SOW, inspect extracted terms against physical PDF pages, resolve missing details, and confirm a revision. |
| Grounded planning | Review milestones, tasks, contractual coverage, and citations linked to the exact version, chunk, and page. |
| Staffing and approval | Check recommended assignments, skills, dependencies, and available time. Adjust staffing and approve the exact feasible proposal. |
| Project and onboarding | View the committed timeline, team and audit history, render the onboarding report, and review client communication drafts and delivery history. |

## Architecture and stack

React, Vite and TypeScript provide the workspace. FastAPI and SQLAlchemy validate model outputs and enforce scoped operations. LangGraph orchestrates four bounded AI roles for Contract Analysis, Planning, Allocation and Communication using Groq GPT-OSS 120B. The pinned BGE-small-en-v1.5 model runs through CPU ONNX Runtime, and pgvector ranks passages from private company documents. PostgreSQL and Alembic manage records and schema revisions. Supabase provides Auth, PostgreSQL and private Storage. Render serves the frontend and backend.

The backend validates contract evidence and citation identities, computes schedule feasibility, and rechecks capacity at approval. One transaction creates the project and reservations and records the audit trail. Outbound email has a separate approval and dispatch boundary. [Architecture and approval details](docs/architecture.md)

## Verified results

- Both Render services deployed from release commit `f32b6ec`. The public health route was healthy. Authenticated dashboard and database access, Atlas timeline, onboarding report, and historical Delivered email were verified.
- All eight knowledge documents were accessible. Live BGE semantic retrieval returned four relevant passages with cosine similarities of `0.701`, `0.635`, `0.628`, and `0.609`.
- The saved Atlas project contains three milestones, five tasks, six covered obligations, and five canonical citations. A manager assisted with its final staffing. A separate automated Allocation qualification scheduled all five tasks against a read-only Atlas snapshot.

## Workflow screenshots

These crops come from the deployed demo. Account details, personal email addresses, and private identifiers are redacted.

### Semantic retrieval

[![Four ranked passages with document versions, page references, and similarity scores](docs/screenshots/showcase/semantic-retrieval.png)](docs/screenshots/showcase/semantic-retrieval.png)

“Project kickoff checklist and scope validation” returned four ranked passages. Each result shows its source document, version, page, and cosine similarity.

### Contract extraction and PDF evidence

[![Extracted Atlas objectives and deliverables with a selected excerpt from physical PDF page 2](docs/screenshots/showcase/contract-evidence.png)](docs/screenshots/showcase/contract-evidence.png)

The selected PDF excerpt supports the first extracted deliverable and its due date. Fields marked Missing remain visible in the contract facts.

### Client onboarding report

[![Approved Atlas onboarding report with project dates, scheduled effort, and three milestone completion dates](docs/screenshots/showcase/onboarding-milestones.png)](docs/screenshots/showcase/onboarding-milestones.png)

The approved report lists the scheduled completion date for each milestone and the project's total scheduled effort.

<details>
<summary>Scheduled assignments and report provenance</summary>

[![Five scheduled assignments with assignees, reserved effort, and report provenance](docs/screenshots/showcase/onboarding-assignments.png)](docs/screenshots/showcase/onboarding-assignments.png)

The assignment section shows dates and reserved effort for all five tasks. The provenance section records the contract revision, pinned SOW version, and approved proposal.

</details>

### Email delivery audit

[![Historical Delivered status and audit entries for a blocked dispatch, dispatch claim, provider acceptance, and recipient confirmation](docs/screenshots/showcase/email-delivery-audit.png)](docs/screenshots/showcase/email-delivery-audit.png)

The historical audit records an earlier blocked dispatch, a later provider acceptance, and the recipient confirmation used to reconcile delivery.

<details>
<summary>Approved email preview</summary>

[![Approved exact Atlas project confirmation showing the subject and redacted recipient](docs/screenshots/showcase/approved-email.png)](docs/screenshots/showcase/approved-email.png)

The saved draft is marked Approved exact draft. The preview shows the subject and opening of the confirmation email.

</details>

### Full-page captures

- [Manager dashboard with pending and failed initiations](docs/screenshots/dashboard.png)
- [Contract workspace, extracted facts, and PDF evidence](docs/screenshots/contract-analysis.png)
- [Semantic search results and knowledge library](docs/screenshots/semantic-search.png)
- [Committed Atlas timeline and selected task details](docs/screenshots/project-timeline.png)
- [Complete client onboarding report](docs/screenshots/onboarding-report.png)
- [Full approved email, delivery status, and audit history](docs/screenshots/email-delivery.png)

## Local setup

Use Python 3.12 and Node.js 24. The commands below use PowerShell from the source root. The health route starts without credentials or a database.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".\backend[test]"
npm.cmd --prefix frontend ci
Copy-Item .env.example .env
Copy-Item frontend/.env.example frontend/.env.local
```

Start each process in its own terminal at the source root.

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

```powershell
npm.cmd --prefix frontend run dev
```

Open [the local workspace](http://127.0.0.1:5173). Check [local API health](http://127.0.0.1:8000/api/v1/health).

### Use the authenticated workflow

Use a separate Supabase development project you control. Before running the workspace, configure Auth, the private `clientlaunch-documents` Storage bucket, and PostgreSQL with the `vector` extension in the `extensions` schema. Keep the application and checkpoint schemas out of the Supabase Data API. Obtain the database CA certificate for your project. The backend templates name the required settings and keep privileged values empty.

Set `CLIENTLAUNCH_SUPABASE_URL`, `CLIENTLAUNCH_SUPABASE_PUBLISHABLE_KEY`, and the server-side `CLIENTLAUNCH_SUPABASE_SECRET_KEY` in the root `.env`. Set the matching project URL and publishable key as `VITE_SUPABASE_URL` and `VITE_SUPABASE_PUBLISHABLE_KEY` in `frontend/.env.local`. Keep database and provider credentials server-side. To provision a fresh development database and test manager, follow the [database setup steps](docs/database-design.md#initialize-a-development-database).

Set `GROQ_API_KEY` only when using the generation features. Keep email dispatch and LangSmith tracing disabled for the demo. The local embedding path uses verified CPU assets. Provision the model and run the synthetic retrieval check from the source root.

```powershell
.\.venv\Scripts\python.exe -m backend.scripts.verify_local_embeddings --download
.\.venv\Scripts\python.exe -m backend.scripts.verify_local_embeddings
```

The optional `CLIENTLAUNCH_BGE_MODEL_DIR` setting selects a local asset directory. Upload synthetic SOW and knowledge PDFs through the manager workspace. The [demo walkthrough](docs/portfolio-release.md#demo-walkthrough) describes the views to show.

### Offline checks

```powershell
.\.venv\Scripts\python.exe -m pytest backend/tests/test_health.py backend/tests/test_staffing.py -q
node --test frontend/tests/*.test.mjs
npm.cmd --prefix frontend run lint
```

The backend tests use offline fixtures or intercepted transports. The separate disposable PostgreSQL CI workflow tests migrations against a pgvector service.

## Known limitations

Render Free cold starts can delay the first request. Render memory metrics were unavailable, and sustained load and a fresh end-to-end agent workflow on Render remain unverified. Planning reliability across new contracts remains unproven. Rate limits, output validation, and missing contract information can stop an initiation for review. The scheduler uses a bounded search and may leave staffing gaps for a manager to resolve. Scanned PDFs require prior OCR. Outbound delivery and tracing are disabled in the deployed demo.

## License

Original ClientLaunch AI source and documentation are available under the [MIT License](LICENSE). Third-party components retain their own licenses. See the [Lucide and Feather icon notices](frontend/public/licenses/lucide.txt) and the [browser runtime notices](frontend/public/licenses/browser-runtime.txt).

Python and npm dependencies are installed from their package manifests. Preserve their upstream license files and any applicable notices when redistributing built artifacts or dependencies. The pinned [BGE model](https://huggingface.co/BAAI/bge-small-en-v1.5/tree/5c38ec7c405ec4b44b94cc5a9bb96e735b38267a) is separately MIT-licensed and provisioned during setup or build. Preserve its upstream notice if redistributing the model files.
