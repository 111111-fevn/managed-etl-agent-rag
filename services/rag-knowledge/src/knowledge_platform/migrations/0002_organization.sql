ALTER TABLE departments ADD CONSTRAINT departments_not_self_parent CHECK (parent_id IS DISTINCT FROM id);

CREATE TABLE organization_audits (
    id text PRIMARY KEY,
    actor_id text NOT NULL,
    actor_name text NOT NULL,
    entity_type text NOT NULL,
    entity_id text NOT NULL,
    action text NOT NULL,
    before_data jsonb,
    after_data jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX organization_audits_entity_idx ON organization_audits(entity_type, entity_id, created_at DESC);
