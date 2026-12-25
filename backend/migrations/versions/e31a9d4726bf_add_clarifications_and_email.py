"""Add scoped clarification history and separately approved email delivery."""

from alembic import op

revision = "e31a9d4726bf"
down_revision = "c7d2916ae4f0"
branch_labels = None
depends_on = None

_INSERTS = {
    "clarifications": "id, organization_id, initiation_id, contract_revision_id, supersedes_id, issue_key, question",
    "email_drafts": (
        "id, organization_id, initiation_id, contract_revision_id, clarification_id, project_id, created_by, "
        "purpose, slot_key, revision_no, recipient, subject, body, selection"
    ),
    "email_deliveries": "id, organization_id, initiation_id, draft_id, approval_id, slot_key",
}
_UPDATES = {
    "clarifications": "state, answer_revision_id, response, response_source, recorded_by, recorded_at",
    "email_deliveries": (
        "draft_id, approval_id, status, dispatch_claimed_at, dispatch_token, provider_message_id, accepted_at, "
        "delivered_at, last_error_code, updated_at"
    ),
}


_SCHEMA = {
    "clarifications": (
        """
        CREATE TABLE clientlaunch.clarifications (
            id UUID DEFAULT gen_random_uuid() NOT NULL,
            organization_id UUID NOT NULL,
            initiation_id UUID NOT NULL,
            contract_revision_id UUID NOT NULL,
            answer_revision_id UUID,
            supersedes_id UUID,
            issue_key TEXT NOT NULL,
            question JSONB NOT NULL,
            state TEXT DEFAULT 'open' NOT NULL,
            response TEXT,
            response_source TEXT,
            recorded_by UUID,
            recorded_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            CONSTRAINT pk_clarifications PRIMARY KEY (id),
            CONSTRAINT uq_clarifications_organization_id_initiation_id_id UNIQUE (organization_id, initiation_id, id),
            CONSTRAINT uq_clarifications_exact_source UNIQUE (organization_id, initiation_id, id, contract_revision_id),
            CONSTRAINT uq_clarifications_revision_question UNIQUE (organization_id, initiation_id, contract_revision_id, issue_key),
            CONSTRAINT fk_clarifications_organization_id_initiation_id_initiations FOREIGN KEY(organization_id, initiation_id) REFERENCES clientlaunch.initiations (organization_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT fk_clarifications_question_revision FOREIGN KEY(organization_id, initiation_id, contract_revision_id) REFERENCES clientlaunch.contract_revisions (organization_id, initiation_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT fk_clarifications_answer_revision FOREIGN KEY(organization_id, initiation_id, answer_revision_id) REFERENCES clientlaunch.contract_revisions (organization_id, initiation_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT fk_clarifications_previous FOREIGN KEY(organization_id, initiation_id, supersedes_id) REFERENCES clientlaunch.clarifications (organization_id, initiation_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT fk_clarifications_organization_id_recorded_by_profiles FOREIGN KEY(organization_id, recorded_by) REFERENCES clientlaunch.profiles (organization_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT ck_clarifications_references CHECK (id <> supersedes_id AND contract_revision_id <> answer_revision_id),
            CONSTRAINT ck_clarifications_question CHECK (issue_key ~ '^[a-f0-9]{64}$' AND jsonb_typeof(question) = 'object'),
            CONSTRAINT ck_clarifications_answer CHECK ((state = 'answered' AND response IS NOT NULL AND response ~ '[^[:space:]]' AND length(response) <= 600 AND response_source IS NOT NULL AND response_source IN ('manager_input','recorded_client_reply') AND recorded_by IS NOT NULL AND recorded_at >= created_at AND recorded_at IS NOT NULL AND answer_revision_id IS NOT NULL) OR (state IN ('open','cancelled') AND response IS NULL AND response_source IS NULL AND recorded_by IS NULL AND recorded_at IS NULL AND answer_revision_id IS NULL))
        );
        """,
        "CREATE INDEX ix_clarifications_history ON clientlaunch.clarifications (organization_id, initiation_id, created_at, id)",
        "CREATE UNIQUE INDEX uq_clarifications_superseded ON clientlaunch.clarifications (organization_id, initiation_id, supersedes_id) WHERE supersedes_id IS NOT NULL",
    ),
    "email_drafts": (
        """
        CREATE TABLE clientlaunch.email_drafts (
            id UUID DEFAULT gen_random_uuid() NOT NULL,
            organization_id UUID NOT NULL,
            initiation_id UUID NOT NULL,
            contract_revision_id UUID NOT NULL,
            clarification_id UUID,
            project_id UUID,
            created_by UUID NOT NULL,
            purpose TEXT NOT NULL,
            slot_key TEXT NOT NULL,
            revision_no INTEGER NOT NULL,
            recipient TEXT NOT NULL,
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            selection JSONB NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            CONSTRAINT pk_email_drafts PRIMARY KEY (id),
            CONSTRAINT uq_email_drafts_organization_id_initiation_id_id UNIQUE (organization_id, initiation_id, id),
            CONSTRAINT uq_email_drafts_exact_slot UNIQUE (organization_id, initiation_id, id, slot_key),
            CONSTRAINT uq_email_drafts_slot_revision UNIQUE (organization_id, initiation_id, slot_key, revision_no),
            CONSTRAINT fk_email_drafts_organization_id_initiation_id_initiations FOREIGN KEY(organization_id, initiation_id) REFERENCES clientlaunch.initiations (organization_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT fk_email_drafts_contract FOREIGN KEY(organization_id, initiation_id, contract_revision_id) REFERENCES clientlaunch.contract_revisions (organization_id, initiation_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT fk_email_drafts_clarification FOREIGN KEY(organization_id, initiation_id, clarification_id, contract_revision_id) REFERENCES clientlaunch.clarifications (organization_id, initiation_id, id, contract_revision_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT fk_email_drafts_project FOREIGN KEY(organization_id, initiation_id, project_id) REFERENCES clientlaunch.projects (organization_id, initiation_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT fk_email_drafts_organization_id_created_by_profiles FOREIGN KEY(organization_id, created_by) REFERENCES clientlaunch.profiles (organization_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT ck_email_drafts_purpose CHECK ((purpose = 'clarification' AND clarification_id IS NOT NULL AND project_id IS NULL AND slot_key = 'clarification:' || clarification_id::text) OR (purpose IN ('project_confirmation','kickoff') AND clarification_id IS NULL AND project_id IS NOT NULL AND slot_key = purpose)),
            CONSTRAINT ck_email_drafts_content CHECK (revision_no > 0 AND recipient ~ '[^[:space:]]' AND length(recipient) <= 254 AND subject ~ '[^[:space:]]' AND length(subject) <= 240 AND body ~ '[^[:space:]]' AND length(body) <= 8000 AND jsonb_typeof(selection) = 'object')
        );
        """,

    ),
    "email_deliveries": (
        """
        CREATE TABLE clientlaunch.email_deliveries (
            id UUID DEFAULT gen_random_uuid() NOT NULL,
            organization_id UUID NOT NULL,
            initiation_id UUID NOT NULL,
            draft_id UUID NOT NULL,
            approval_id UUID NOT NULL,
            slot_key TEXT NOT NULL,
            approval_decision TEXT DEFAULT 'approve' NOT NULL,
            status TEXT DEFAULT 'pending' NOT NULL,
            dispatch_claimed_at TIMESTAMP WITH TIME ZONE,
            dispatch_token UUID,
            provider_message_id TEXT,
            accepted_at TIMESTAMP WITH TIME ZONE,
            delivered_at TIMESTAMP WITH TIME ZONE,
            last_error_code TEXT,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            CONSTRAINT pk_email_deliveries PRIMARY KEY (id),
            CONSTRAINT uq_email_deliveries_organization_id_initiation_id_slot_key UNIQUE (organization_id, initiation_id, slot_key),
            CONSTRAINT uq_email_deliveries_dispatch_token UNIQUE (dispatch_token),
            CONSTRAINT fk_email_deliveries_exact_draft FOREIGN KEY(organization_id, initiation_id, draft_id, slot_key) REFERENCES clientlaunch.email_drafts (organization_id, initiation_id, id, slot_key) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT fk_email_deliveries_exact_approval FOREIGN KEY(organization_id, initiation_id, approval_id, draft_id, approval_decision) REFERENCES clientlaunch.approvals (organization_id, initiation_id, id, email_draft_id, decision) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT ck_email_deliveries_approved CHECK (approval_decision = 'approve'),
            CONSTRAINT ck_email_deliveries_status CHECK (status IN ('pending','dispatching','provider_accepted','delivered','failed','uncertain')),
            CONSTRAINT ck_email_deliveries_claim CHECK ((status = 'pending' AND dispatch_claimed_at IS NULL AND dispatch_token IS NULL) OR (status <> 'pending' AND dispatch_claimed_at IS NOT NULL AND dispatch_token IS NOT NULL AND dispatch_claimed_at >= created_at)),
            CONSTRAINT ck_email_deliveries_provider_outcome CHECK ((provider_message_id IS NULL) = (accepted_at IS NULL) AND (accepted_at IS NULL OR (status NOT IN ('pending','dispatching') AND accepted_at >= dispatch_claimed_at)) AND (status NOT IN ('provider_accepted','delivered') OR accepted_at IS NOT NULL) AND (status = 'delivered') = (delivered_at IS NOT NULL) AND delivered_at >= accepted_at)
        );
        """,
        "CREATE INDEX ix_email_deliveries_history ON clientlaunch.email_deliveries (organization_id, status, updated_at, id)",
        "CREATE UNIQUE INDEX uq_email_deliveries_provider_id ON clientlaunch.email_deliveries (provider_message_id) WHERE provider_message_id IS NOT NULL",
    ),
}


def _create(name):
    for statement in _SCHEMA[name]:
        op.execute(statement)


def _protect_history():
    op.execute("""
        CREATE FUNCTION clientlaunch.guard_clarification_history() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $m6_reply$
        BEGIN
            IF OLD.state <> 'open' OR NEW.state NOT IN ('answered', 'cancelled') THEN
                RAISE EXCEPTION 'Invalid clarification history transition' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $m6_reply$
    """)
    op.execute("""
        CREATE FUNCTION clientlaunch.guard_email_delivery_history() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $m6_delivery$
        BEGIN
            IF OLD.status = 'pending' THEN
                IF NEW.status = 'pending' OR (
                    NEW.status = 'dispatching' AND ROW(NEW.draft_id, NEW.approval_id)
                        IS NOT DISTINCT FROM ROW(OLD.draft_id, OLD.approval_id)
                ) THEN
                    RETURN NEW;
                END IF;
            ELSIF ROW(NEW.draft_id, NEW.approval_id, NEW.dispatch_token, NEW.dispatch_claimed_at)
                    IS NOT DISTINCT FROM ROW(OLD.draft_id, OLD.approval_id, OLD.dispatch_token, OLD.dispatch_claimed_at)
                AND (OLD.provider_message_id IS NULL OR ROW(NEW.provider_message_id, NEW.accepted_at)
                    IS NOT DISTINCT FROM ROW(OLD.provider_message_id, OLD.accepted_at))
                AND (
                    (OLD.status = 'dispatching' AND NEW.status IN ('provider_accepted', 'failed', 'uncertain')) OR
                    (OLD.status = 'uncertain' AND NEW.status IN ('provider_accepted', 'delivered', 'failed')) OR
                    (OLD.status = 'provider_accepted' AND NEW.status IN ('delivered', 'failed'))
                ) THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'Invalid email delivery history transition' USING ERRCODE = '23514';
        END;
        $m6_delivery$
    """)
    for table, function in (("clarifications", "guard_clarification_history"),
                            ("email_deliveries", "guard_email_delivery_history")):
        op.execute(f"REVOKE EXECUTE ON FUNCTION clientlaunch.{function}() FROM PUBLIC, clientlaunch_runtime")
        op.execute(f"CREATE TRIGGER {function} BEFORE UPDATE ON clientlaunch.{table} "
                   f"FOR EACH ROW EXECUTE FUNCTION clientlaunch.{function}()")


def upgrade():
    _create("clarifications")
    op.execute("ALTER TABLE clientlaunch.projects ADD CONSTRAINT uq_projects_initiation_identity "
               "UNIQUE (organization_id, initiation_id, id)")
    _create("email_drafts")
    op.execute("""
        ALTER TABLE clientlaunch.approvals
            ADD COLUMN email_draft_id uuid,
            ALTER COLUMN proposal_revision_id DROP NOT NULL,
            DROP CONSTRAINT ck_approvals_decision,
            ADD CONSTRAINT ck_approvals_decision CHECK (
                (proposal_revision_id IS NOT NULL AND email_draft_id IS NULL AND decision IN ('approve','reject')) OR
                (proposal_revision_id IS NULL AND email_draft_id IS NOT NULL AND decision IN ('approve','skip'))
            ),
            ADD CONSTRAINT fk_approvals_exact_email FOREIGN KEY (organization_id, initiation_id, email_draft_id)
                REFERENCES clientlaunch.email_drafts (organization_id, initiation_id, id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            ADD CONSTRAINT uq_approvals_email_execution_target
                UNIQUE (organization_id, initiation_id, id, email_draft_id, decision)
    """)
    op.execute("CREATE UNIQUE INDEX uq_approvals_email ON clientlaunch.approvals (organization_id, email_draft_id) "
               "WHERE email_draft_id IS NOT NULL")
    _create("email_deliveries")
    _protect_history()
    for name, columns in _INSERTS.items():
        op.execute(f"GRANT SELECT, INSERT ({columns}) ON clientlaunch.{name} TO clientlaunch_runtime")
    for name, columns in _UPDATES.items():
        op.execute(f"GRANT UPDATE ({columns}) ON clientlaunch.{name} TO clientlaunch_runtime")
    op.execute("GRANT INSERT (email_draft_id) ON clientlaunch.approvals TO clientlaunch_runtime")


def downgrade():
    # Serialize the empty-history check with writers before removing any M6 sources.
    op.execute("LOCK TABLE clientlaunch.clarifications, clientlaunch.email_drafts IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $m6_history$
        BEGIN
            IF EXISTS (SELECT 1 FROM clientlaunch.clarifications) OR EXISTS (SELECT 1 FROM clientlaunch.email_drafts) THEN
                RAISE EXCEPTION 'M6 history prevents downgrade' USING ERRCODE = '23514';
            END IF;
        END
        $m6_history$
    """)
    op.execute("ALTER TABLE clientlaunch.approvals ALTER COLUMN proposal_revision_id SET NOT NULL")
    op.drop_table("email_deliveries", schema="clientlaunch")
    op.execute("REVOKE INSERT (email_draft_id) ON clientlaunch.approvals FROM clientlaunch_runtime")
    op.drop_index("uq_approvals_email", table_name="approvals", schema="clientlaunch")
    op.execute("""
        ALTER TABLE clientlaunch.approvals
            DROP CONSTRAINT fk_approvals_exact_email,
            DROP CONSTRAINT uq_approvals_email_execution_target,
            DROP CONSTRAINT ck_approvals_decision,
            DROP COLUMN email_draft_id,
            ADD CONSTRAINT ck_approvals_decision CHECK (decision IN ('approve', 'reject'))
    """)
    op.drop_table("email_drafts", schema="clientlaunch")
    op.drop_table("clarifications", schema="clientlaunch")
    op.execute("DROP FUNCTION clientlaunch.guard_email_delivery_history()")
    op.execute("DROP FUNCTION clientlaunch.guard_clarification_history()")
    op.execute("ALTER TABLE clientlaunch.projects DROP CONSTRAINT uq_projects_initiation_identity")
