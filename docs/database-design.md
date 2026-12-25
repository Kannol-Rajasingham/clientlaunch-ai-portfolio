# Database design and local development setup

The `clientlaunch` schema stores tenant-scoped directory data, initiations, immutable contract and proposal revisions, knowledge metadata and embeddings, projects and reservations, approvals, and communication audits. Auth identities are mapped to active manager profiles. A private Storage bucket contains source PDFs. The API resolves document, version, chunk, and physical page citations from scoped records.

The migration login owns the application schema. The runtime login has the narrower grants in the migrations. Keep both the application and checkpoint schemas private. The approval transaction validates the exact proposal revision, dependencies, staffing capacity, and tenant scope before recording the approval and project. The database migrations are the schema source of truth.

## Initialize a development database

These commands are for a fresh Supabase project you control. They provision database roles and apply migrations to that project. The public demo project is separate.

1. Set up Supabase Auth, enable pgvector in the `extensions` schema, create the private `clientlaunch-documents` bucket, and leave the app and checkpoint schemas out of the Data API. Obtain the project's CA certificate and session-pooler DSN. Create a confirmed manager user in the Auth dashboard.
2. Copy the environment examples as described in the [README](../README.md#local-setup). Fill the Supabase settings. Set `CLIENTLAUNCH_DATABASE_URL` locally to the operator session-pooler URL with `sslmode=verify-full` and `sslrootcert` pointing at your CA. Keep the two scoped database URLs empty before provisioning. Run from the source root to provision and verify the role boundary. The script writes the two generated scoped URLs to the ignored root `.env`.
3. Render the migration SQL for review, then apply it to the verified development target. Seed synthetic company data and link the confirmed Auth user to the manager profile.
4. Keep the operator and migration credentials out of the deployed backend. Restart the local workspace after changing settings.

```powershell
$caFile = Read-Host 'Absolute path to your Supabase CA certificate'
$projectRef = Read-Host 'Your development Supabase project reference'
$authUserId = Read-Host 'Your confirmed development Auth user ID'
.\.venv\Scripts\python.exe -m backend.scripts.database_bootstrap --ca-file "$caFile" --provision-approved-dev
.\.venv\Scripts\python.exe -m alembic -c backend/alembic.ini upgrade --sql head
.\.venv\Scripts\python.exe -m alembic -c backend/alembic.ini -x "target=$projectRef" -x apply=true upgrade head
.\.venv\Scripts\python.exe -m backend.scripts.seed_nexora --target "$projectRef" --apply
.\.venv\Scripts\python.exe -m backend.scripts.provision_manager --target "$projectRef" --auth-user-id "$authUserId" --display-name 'Demo Manager' --apply
```

Check each command succeeded before continuing. Store the CA path in the database URL as a URL-encoded query-parameter value. Keep local credentials and certificates outside the publication.
