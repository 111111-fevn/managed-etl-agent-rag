ALTER TABLE chat_conversations ADD COLUMN deleted_at timestamptz;
ALTER TABLE chat_turns ADD COLUMN evidence_complete boolean NOT NULL DEFAULT false;
ALTER TABLE chat_turns ADD COLUMN evidence_count integer NOT NULL DEFAULT 0;
