CREATE TABLE faqs (
 id text PRIMARY KEY, kb_id text NOT NULL REFERENCES knowledge_bases(id),
 candidate_id text, created_by text NOT NULL REFERENCES users(id),
 published_version text NOT NULL, revision bigint NOT NULL DEFAULT 1,
 acl_revision bigint NOT NULL DEFAULT 1, acl_global boolean NOT NULL DEFAULT false,
 status text NOT NULL DEFAULT 'published' CHECK(status IN ('published','withdrawn')),
 enabled boolean NOT NULL DEFAULT true, reviewed_by text NOT NULL REFERENCES users(id),
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX faqs_candidate ON faqs(candidate_id) WHERE candidate_id IS NOT NULL;
CREATE TABLE faq_versions (
 faq_id text NOT NULL REFERENCES faqs(id), version text NOT NULL,
 question text NOT NULL, answer text NOT NULL, variants jsonb NOT NULL,
 source_refs jsonb NOT NULL DEFAULT '[]', reviewed_by text NOT NULL REFERENCES users(id),
 snapshot_id text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(faq_id,version)
);
CREATE TABLE faq_managers(faq_id text NOT NULL REFERENCES faqs(id),user_id text NOT NULL REFERENCES users(id),PRIMARY KEY(faq_id,user_id));
CREATE TABLE faq_acl_departments(faq_id text NOT NULL REFERENCES faqs(id),subject_id text NOT NULL REFERENCES departments(id),PRIMARY KEY(faq_id,subject_id));
CREATE TABLE faq_acl_roles(faq_id text NOT NULL REFERENCES faqs(id),subject_id text NOT NULL REFERENCES roles(id),PRIMARY KEY(faq_id,subject_id));
CREATE TABLE faq_acl_users(faq_id text NOT NULL REFERENCES faqs(id),subject_id text NOT NULL REFERENCES users(id),PRIMARY KEY(faq_id,subject_id));
ALTER TABLE chat_used_evidence DROP CONSTRAINT chat_used_evidence_pkey;
ALTER TABLE chat_used_evidence ALTER COLUMN document_id DROP NOT NULL, ALTER COLUMN document_version DROP NOT NULL,
 ALTER COLUMN chunk_id DROP NOT NULL, ALTER COLUMN chunk_version DROP NOT NULL;
ALTER TABLE chat_used_evidence ADD COLUMN faq_id text, ADD COLUMN faq_version text, ADD COLUMN identity_key text;
UPDATE chat_used_evidence SET identity_key=concat_ws(':',knowledge_base_id,document_id,document_version,chunk_id,chunk_version);
ALTER TABLE chat_used_evidence ALTER COLUMN identity_key SET NOT NULL;
ALTER TABLE chat_used_evidence ADD PRIMARY KEY(message_id,identity_key);
ALTER TABLE chat_citations ALTER COLUMN document_id DROP NOT NULL, ALTER COLUMN document_version DROP NOT NULL,
 ALTER COLUMN chunk_id DROP NOT NULL, ALTER COLUMN chunk_version DROP NOT NULL;
ALTER TABLE chat_citations ADD COLUMN faq_id text, ADD COLUMN faq_version text;
CREATE UNIQUE INDEX chat_citations_faq ON chat_citations(message_id,knowledge_base_id,faq_id,faq_version) WHERE kind='faq';
