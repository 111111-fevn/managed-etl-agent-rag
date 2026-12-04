-- Effective model snapshots also identify environment-only configuration changes.
-- Secrets, their fingerprints, and the caller's open transaction are excluded.
CREATE TABLE model_effective_versions (
    version text PRIMARY KEY,
    configuration jsonb NOT NULL,
    database_revision bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
