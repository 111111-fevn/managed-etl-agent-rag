-- A gap belongs to one question owner: operation-scope grants never share task state.
CREATE TABLE knowledge_gaps (
 id text PRIMARY KEY, owner_id text NOT NULL REFERENCES users(id),
 question text NOT NULL, normalized_question text NOT NULL,
 status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','in_progress','resolved','reopened')),
 revision bigint NOT NULL DEFAULT 1, evaluation jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(owner_id,normalized_question)
);
CREATE TABLE knowledge_gap_occurrences (
 request_id text PRIMARY KEY REFERENCES chat_turns(request_id) ON DELETE CASCADE,
 gap_id text NOT NULL REFERENCES knowledge_gaps(id) ON DELETE CASCADE,
 evaluation jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX knowledge_gap_recent ON knowledge_gap_occurrences(gap_id,created_at DESC);
CREATE TABLE knowledge_gap_tasks (
 id text PRIMARY KEY, gap_id text NOT NULL REFERENCES knowledge_gaps(id) ON DELETE CASCADE,
 assignee_id text NOT NULL REFERENCES users(id), created_by text NOT NULL REFERENCES users(id),
 status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','in_progress','resolved','cancelled')),
 document_id text, document_version text, note text NOT NULL DEFAULT '', revision bigint NOT NULL DEFAULT 1,
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
 FOREIGN KEY(document_id,document_version) REFERENCES knowledge_document_versions(document_id,version),
 CHECK ((document_id IS NULL) = (document_version IS NULL))
);
CREATE UNIQUE INDEX knowledge_gap_one_active_task ON knowledge_gap_tasks(gap_id)
 WHERE status IN ('open','in_progress');
CREATE TABLE knowledge_gap_task_changes (
 id text PRIMARY KEY, task_id text NOT NULL REFERENCES knowledge_gap_tasks(id) ON DELETE CASCADE,
 actor_id text NOT NULL REFERENCES users(id), action text NOT NULL, data jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE knowledge_gap_verifications (
 id text PRIMARY KEY, task_id text NOT NULL REFERENCES knowledge_gap_tasks(id) ON DELETE CASCADE,
 idempotency_key text NOT NULL, actor_id text NOT NULL REFERENCES users(id),
 status text NOT NULL CHECK (status IN ('running','passed','insufficient','technical_error')),
 task_revision bigint NOT NULL, gap_revision bigint NOT NULL, owner_revision bigint NOT NULL,
 document_id text NOT NULL, document_version text NOT NULL,
 policy jsonb NOT NULL, evaluation jsonb, retrieval jsonb, failure_code text,
 created_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
 UNIQUE(task_id,idempotency_key)
);
CREATE UNIQUE INDEX knowledge_gap_one_running_verification ON knowledge_gap_verifications(task_id)
 WHERE status='running';
