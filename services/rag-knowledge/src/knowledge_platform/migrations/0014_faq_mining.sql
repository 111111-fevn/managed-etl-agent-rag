CREATE TABLE faq_mining_configs (
 id text PRIMARY KEY, owner_id text NOT NULL REFERENCES users(id), name text NOT NULL,
 user_ids text[] NOT NULL DEFAULT '{}', department_ids text[] NOT NULL DEFAULT '{}',
 enabled boolean NOT NULL DEFAULT true, interval_minutes integer NOT NULL CHECK(interval_minutes>=1),
 window_days integer NOT NULL CHECK(window_days BETWEEN 1 AND 365),
 min_frequency integer NOT NULL CHECK(min_frequency>=2),
 semantic_threshold double precision NOT NULL CHECK(semantic_threshold>0 AND semantic_threshold<=1),
 revision bigint NOT NULL DEFAULT 1, next_run_at timestamptz NOT NULL DEFAULT now(),
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE faq_mining_jobs (
 id text PRIMARY KEY, config_id text NOT NULL REFERENCES faq_mining_configs(id),
 owner_id text NOT NULL REFERENCES users(id), idempotency_key text NOT NULL,
 trigger text NOT NULL, status text NOT NULL DEFAULT 'queued', attempt integer NOT NULL DEFAULT 0,
 lease_token text, lease_expires_at timestamptz, error_code text,
 config_snapshot jsonb NOT NULL, scope_snapshot jsonb, evaluation jsonb,
 window_start timestamptz NOT NULL, window_end timestamptz NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
 UNIQUE(owner_id,idempotency_key)
);
CREATE INDEX faq_mining_jobs_claim ON faq_mining_jobs(status,created_at);
CREATE TABLE faq_candidates (
 id text PRIMARY KEY, config_id text NOT NULL REFERENCES faq_mining_configs(id),
 owner_id text NOT NULL REFERENCES users(id), cluster_key text NOT NULL,
 question text NOT NULL, answer text, status text NOT NULL DEFAULT 'pending',
 revision bigint NOT NULL DEFAULT 1, evaluation jsonb NOT NULL,
 window_start timestamptz NOT NULL, window_end timestamptz NOT NULL,
 reviewed_by text REFERENCES users(id), reviewed_at timestamptz, review_scope jsonb, review_evidence jsonb,
 last_job_id text NOT NULL REFERENCES faq_mining_jobs(id),
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(config_id,cluster_key)
);
CREATE TABLE faq_candidate_members (
 candidate_id text NOT NULL REFERENCES faq_candidates(id), request_id text NOT NULL REFERENCES chat_turns(request_id),
 PRIMARY KEY(candidate_id,request_id)
);
CREATE TABLE faq_candidate_reviews (
 id text PRIMARY KEY, candidate_id text NOT NULL REFERENCES faq_candidates(id), actor_id text NOT NULL REFERENCES users(id),
 action text NOT NULL, revision_before bigint NOT NULL, revision_after bigint NOT NULL,
 question text, answer text, reason text, created_at timestamptz NOT NULL DEFAULT now()
);
