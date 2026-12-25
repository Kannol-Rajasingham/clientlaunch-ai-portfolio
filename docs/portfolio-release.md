# Demo walkthrough and Render deployment

[Live workspace](https://clientlaunch-ai-web.onrender.com) · [API health](https://clientlaunch-ai.onrender.com/api/v1/health)

## Demo walkthrough

Use an authorized manager account and the saved Atlas project. The saved views can be shown without generating a new plan or sending an email.

1. Open the completed Atlas initiation. Show the confirmed contract, page evidence, and revision history.
2. Open Project Planning. Show the six covered obligations and five canonical citations, then open a citation to see its exact document version, chunk, and page.
3. Open staffing and scheduling. Show the feasible approved schedule and the manager-assisted staffing revision.
4. Open the committed project. Show three milestones, five tasks, five assignments across four employees, and the recorded approval.
5. Open the onboarding report and Communication history. Show the historical Delivered entry. Dispatch is disabled in the demo.
6. Explain the separate Allocation qualification. It automatically scheduled five of five tasks against a read-only Atlas snapshot. It ran separately from the hosted project approval.

## Confirmed deployment

Both services deployed from `portfolio-release` at `f32b6ec`. Public health, sign-in, dashboard and database connectivity, Atlas timeline, onboarding, and historical email delivery were verified. All eight knowledge documents were accessible. Live BGE search returned four relevant passages with cosine similarities of `0.701`, `0.635`, `0.628`, and `0.609`.

| Setting | Backend | Frontend |
| --- | --- | --- |
| Render service | Native Python Free, 512 MB RAM, 0.1 CPU | Free Static Site |
| Root directory | `backend` | `frontend` |
| Runtime version setting | `PYTHON_VERSION=3.12.10` | `NODE_VERSION=24.14.1` |
| Build command | `python -m pip install . && PYTHONPATH=.. python -m backend.scripts.verify_local_embeddings --download` | `npm ci --include=dev && npm run build` |
| Start or publish | `python -m uvicorn app.main:app --host 0.0.0.0 --port "$PORT" --workers 1` | `dist` |
| Health check | `/api/v1/health` | |

Set `CLIENTLAUNCH_BGE_MODEL_DIR=./bge-models/5c38ec7c405ec4b44b94cc5a9bb96e735b38267a` for backend build and runtime. The build provisions the pinned BGE ONNX model and tokenizer inside the service directory and checks both size and SHA-256. The runtime loader checks the files again on first use.

Set `VITE_API_BASE_URL=https://clientlaunch-ai.onrender.com` and the public Supabase URL and publishable key at frontend build time. Set `CLIENTLAUNCH_CORS_ALLOWED_ORIGINS=["https://clientlaunch-ai-web.onrender.com"]` on the backend. Keep `CLIENTLAUNCH_BREVO_EMAIL_ENABLED=false` and `CLIENTLAUNCH_LANGSMITH_TRACING=false`.

Keep database and provider secrets in backend environment settings. Store the Supabase CA as a Render Secret File, for example `supabase-ca.pem`, and configure the database connection with `sslmode=verify-full` and `sslrootcert=/etc/secrets/supabase-ca.pem`. Provision and migrate the database separately using operator credentials.

The Free backend can spin down when idle. Render memory metrics were unavailable. Sustained load and a fresh contract-to-project agent run on Render remain unverified. Planning reliability on new contracts remains unproven.
