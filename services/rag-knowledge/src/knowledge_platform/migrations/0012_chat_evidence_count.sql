-- Some installations applied 0009 before evidence_count was added to it.
-- Keep complete dependency validation working on both migration histories.
ALTER TABLE chat_turns ADD COLUMN IF NOT EXISTS evidence_count integer NOT NULL DEFAULT 0;
