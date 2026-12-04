ALTER TABLE faqs ADD COLUMN cache_enabled boolean NOT NULL DEFAULT true;
CREATE TABLE faq_answer_cache (
 question_key text NOT NULL, faq_id text NOT NULL REFERENCES faqs(id) ON DELETE CASCADE,
 faq_version text NOT NULL, rule_version text NOT NULL,
 PRIMARY KEY(question_key,faq_id)
);
