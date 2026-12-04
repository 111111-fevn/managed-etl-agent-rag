CREATE TABLE model_settings (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL DEFAULT 0,
    embedding jsonb NOT NULL DEFAULT '{}',
    chat jsonb NOT NULL DEFAULT '{}',
    embedding_key bytea,
    chat_key bytea
);

CREATE TABLE model_settings_history (
    revision bigint PRIMARY KEY,
    actor_id text NOT NULL REFERENCES users(id),
    configuration jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
