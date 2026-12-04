CREATE TABLE chat_conversations (
 id text PRIMARY KEY, owner_id text NOT NULL REFERENCES users(id),
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX chat_conversations_owner ON chat_conversations(owner_id,updated_at);
CREATE TABLE chat_turns (
 request_id text PRIMARY KEY,
 owner_id text NOT NULL REFERENCES users(id), session_id text,
 conversation_id text NOT NULL REFERENCES chat_conversations(id),
 client_request_id text NOT NULL, idempotency_key text NOT NULL,
 request_fingerprint text NOT NULL, message_id text NOT NULL, question text NOT NULL,
 state text NOT NULL DEFAULT 'accepted',
 result_status text, evidence_status text, failure_code text,
 identity_snapshot jsonb NOT NULL, authz_snapshot jsonb NOT NULL DEFAULT '[]'::jsonb,
 retrieval jsonb, evaluation jsonb, usage jsonb, latency jsonb,
 accepted_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(owner_id,idempotency_key), UNIQUE(owner_id,client_request_id)
);
CREATE INDEX chat_turns_conversation ON chat_turns(conversation_id,accepted_at);
CREATE TABLE chat_used_evidence (
 message_id text NOT NULL, request_id text NOT NULL,
 conversation_id text NOT NULL REFERENCES chat_conversations(id),
 kind text NOT NULL, knowledge_base_id text NOT NULL,
 document_id text NOT NULL, document_version text NOT NULL,
 chunk_id text NOT NULL, chunk_version text NOT NULL, snapshot_id text NOT NULL,
 scheme_identity text, source jsonb NOT NULL, prompt_span jsonb, acl_revision bigint,
 displayed boolean NOT NULL DEFAULT false,
 created_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(message_id,kind,knowledge_base_id,document_id,document_version,chunk_id,chunk_version)
);
CREATE INDEX chat_used_evidence_conversation ON chat_used_evidence(conversation_id,message_id);
CREATE TABLE chat_citations (
 id text PRIMARY KEY, request_id text NOT NULL, conversation_id text NOT NULL,
 message_id text NOT NULL, owner_id text NOT NULL REFERENCES users(id),
 kind text NOT NULL, knowledge_base_id text NOT NULL,
 document_id text NOT NULL, document_version text NOT NULL,
 chunk_id text NOT NULL, chunk_version text NOT NULL, snapshot_id text NOT NULL,
 label text NOT NULL, source jsonb NOT NULL, span jsonb,
 created_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(message_id,kind,knowledge_base_id,document_id,document_version,chunk_id,chunk_version)
);
CREATE INDEX chat_citations_conversation ON chat_citations(conversation_id,message_id);
CREATE TABLE chat_model_calls (
 id text PRIMARY KEY, request_id text NOT NULL, kind text NOT NULL,
 source_request_id text, status text NOT NULL DEFAULT 'planned', outcome text,
 requested_model text, reported_model text, effective_version text,
 input_tokens bigint, output_tokens bigint, total_tokens bigint,
 usage_source text, elapsed_ms bigint, provider_request_id text,
 finish_reason text, cost double precision, error_code text, receipt jsonb,
 started_at timestamptz, completed_at timestamptz, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX chat_model_calls_request ON chat_model_calls(request_id,kind);
CREATE TABLE chat_terminal_events (
 request_id text PRIMARY KEY, outcome text NOT NULL, payload jsonb NOT NULL,
 final_answer text, finished_at timestamptz NOT NULL DEFAULT now(),
 projection_applied_at timestamptz
);
