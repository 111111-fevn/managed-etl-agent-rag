CREATE TABLE knowledge_bases (
 id text PRIMARY KEY, active_snapshot_id text, revision bigint NOT NULL DEFAULT 1
);
INSERT INTO knowledge_bases(id) VALUES ('default');
CREATE TABLE knowledge_documents (
 id text PRIMARY KEY, kb_id text NOT NULL REFERENCES knowledge_bases(id),
 created_by text NOT NULL REFERENCES users(id), format text NOT NULL DEFAULT 'txt',
 enabled boolean NOT NULL DEFAULT true, deleted_at timestamptz,
 published_version text, pending_version text, acl_global boolean NOT NULL DEFAULT false,
 revision bigint NOT NULL DEFAULT 1, acl_revision bigint NOT NULL DEFAULT 1,
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE knowledge_document_managers (
 document_id text REFERENCES knowledge_documents(id), user_id text REFERENCES users(id),
 PRIMARY KEY(document_id,user_id)
);
CREATE INDEX knowledge_managers_user ON knowledge_document_managers(user_id,document_id);
CREATE TABLE knowledge_acl_departments (
 document_id text REFERENCES knowledge_documents(id), subject_id text REFERENCES departments(id),
 PRIMARY KEY(document_id,subject_id)
);
CREATE TABLE knowledge_acl_roles (
 document_id text REFERENCES knowledge_documents(id), subject_id text REFERENCES roles(id),
 PRIMARY KEY(document_id,subject_id)
);
CREATE TABLE knowledge_acl_users (
 document_id text REFERENCES knowledge_documents(id), subject_id text REFERENCES users(id),
 PRIMARY KEY(document_id,subject_id)
);
CREATE INDEX knowledge_acl_department_subject ON knowledge_acl_departments(subject_id,document_id);
CREATE INDEX knowledge_acl_role_subject ON knowledge_acl_roles(subject_id,document_id);
CREATE INDEX knowledge_acl_user_subject ON knowledge_acl_users(subject_id,document_id);
CREATE TABLE knowledge_uploads (
 id text PRIMARY KEY, document_id text NOT NULL REFERENCES knowledge_documents(id),
 uploaded_by text NOT NULL REFERENCES users(id), original_filename text NOT NULL,
 size_bytes bigint NOT NULL, sha256 text NOT NULL, content bytea NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE knowledge_document_versions (
 document_id text REFERENCES knowledge_documents(id), version text NOT NULL,
 upload_id text NOT NULL REFERENCES knowledge_uploads(id), title text NOT NULL, category text NOT NULL DEFAULT '',
 body text, parse_report jsonb, source_catalog jsonb, id_map jsonb, chunk_manifest jsonb,
 chunk_revision text NOT NULL, embedding_profile jsonb NOT NULL, profile_fingerprint text NOT NULL,
 scheme_metadata jsonb, created_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(document_id,version)
);
ALTER TABLE knowledge_documents ADD FOREIGN KEY(id,published_version) REFERENCES knowledge_document_versions(document_id,version);
ALTER TABLE knowledge_documents ADD FOREIGN KEY(id,pending_version) REFERENCES knowledge_document_versions(document_id,version) DEFERRABLE INITIALLY DEFERRED;
CREATE TABLE knowledge_import_tasks (
 id text PRIMARY KEY, kb_id text NOT NULL REFERENCES knowledge_bases(id), document_id text NOT NULL,
 document_version text NOT NULL, upload_id text NOT NULL REFERENCES knowledge_uploads(id),
 submitted_by text NOT NULL REFERENCES users(id), action text NOT NULL,
 idempotency_key text NOT NULL, request_fingerprint text NOT NULL,
 status text NOT NULL DEFAULT 'queued', stage text NOT NULL DEFAULT 'queued', progress integer NOT NULL DEFAULT 0,
 attempt integer NOT NULL DEFAULT 0, lease_owner text, lease_token text, lease_expires_at timestamptz, heartbeat_at timestamptz,
 deadline_at timestamptz NOT NULL, checkpoint jsonb NOT NULL DEFAULT '{}',
 embedding_profile jsonb NOT NULL, profile_fingerprint text NOT NULL, scheme_identity text,
 error_code text, cancel_requested boolean NOT NULL DEFAULT false,
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
 FOREIGN KEY(document_id,document_version) REFERENCES knowledge_document_versions(document_id,version),
 UNIQUE(submitted_by,action,idempotency_key)
);
CREATE INDEX knowledge_tasks_claim ON knowledge_import_tasks(status,lease_expires_at,created_at);
CREATE INDEX knowledge_documents_order ON knowledge_documents(kb_id,updated_at,id);
CREATE TABLE knowledge_publish_operations (
 id text PRIMARY KEY, task_id text UNIQUE NOT NULL REFERENCES knowledge_import_tasks(id),
 kb_id text NOT NULL REFERENCES knowledge_bases(id), document_id text NOT NULL, document_version text NOT NULL,
 base_snapshot_id text, target_snapshot_id text UNIQUE NOT NULL,
 state text NOT NULL DEFAULT 'planned', manifest jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(), finalized_at timestamptz,
 FOREIGN KEY(document_id,document_version) REFERENCES knowledge_document_versions(document_id,version)
);
CREATE TABLE knowledge_model_receipts (
 source_request_id text PRIMARY KEY, task_id text REFERENCES knowledge_import_tasks(id),
 receipt jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE knowledge_audits (
 id text PRIMARY KEY, document_id text NOT NULL REFERENCES knowledge_documents(id),
 actor_id text NOT NULL REFERENCES users(id), actor_name text NOT NULL, action text NOT NULL,
 revision_before bigint NOT NULL, revision_after bigint NOT NULL, before_data jsonb NOT NULL,
 after_data jsonb NOT NULL, request_id text NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX knowledge_audits_document ON knowledge_audits(document_id,created_at,id);
