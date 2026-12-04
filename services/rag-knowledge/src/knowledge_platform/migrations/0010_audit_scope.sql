-- T10 scope-controlled Q&A audit: operational-scope grants and their audit trail.
-- One row per grantee (auditor); a grant is an explicit set of users and/or direct
-- departments whose Q&A the grantee may audit. Absence of a row means no scope, so even
-- a platform admin audits zero turns until a scope is explicitly assigned.
CREATE TABLE audit_operation_scopes (
    grantee_id text PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    user_ids text[] NOT NULL DEFAULT '{}',
    department_ids text[] NOT NULL DEFAULT '{}',
    revision bigint NOT NULL DEFAULT 1,
    created_by text NOT NULL,
    updated_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Immutable trail of every operational-scope assignment (who granted what to whom).
-- No foreign key on grantee_id: history survives even if the grantee is later removed,
-- mirroring organization_audits, which stays organization-only.
CREATE TABLE audit_scope_audits (
    id text PRIMARY KEY,
    actor_id text NOT NULL,
    actor_name text NOT NULL,
    grantee_id text NOT NULL,
    action text NOT NULL,
    before_data jsonb,
    after_data jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_scope_audits_grantee ON audit_scope_audits(grantee_id, created_at DESC, id DESC);
