-- Analytics uses an independent transactional change queue. Never reuse the chat terminal checkpoint.
ALTER TABLE chat_turns ADD COLUMN timing_version text;
ALTER TABLE chat_turns ADD COLUMN first_content_at timestamptz;
ALTER TABLE chat_turns ADD COLUMN measured_retrieval_ms bigint;
ALTER TABLE chat_turns ALTER COLUMN accepted_at SET DEFAULT clock_timestamp();
ALTER TABLE chat_terminal_events ALTER COLUMN finished_at SET DEFAULT clock_timestamp();
CREATE TABLE analytics_visits (
 event_id uuid PRIMARY KEY, owner_id text NOT NULL REFERENCES users(id),
 occurred_at timestamptz NOT NULL, fixture text
);
CREATE INDEX analytics_visits_time ON analytics_visits(occurred_at,owner_id);
CREATE TABLE analytics_pending (
 request_id text PRIMARY KEY REFERENCES chat_turns(request_id) ON DELETE CASCADE,
 changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE analytics_turns (
 request_id text PRIMARY KEY REFERENCES chat_turns(request_id) ON DELETE CASCADE,
 owner_id text NOT NULL REFERENCES users(id), accepted_at timestamptz NOT NULL,
 fact jsonb NOT NULL, projected_at timestamptz NOT NULL, projection_version text NOT NULL
);
CREATE INDEX analytics_turns_window ON analytics_turns(accepted_at,owner_id);
CREATE TABLE analytics_worker_state (
 id boolean PRIMARY KEY DEFAULT true CHECK(id), last_success_at timestamptz, last_error text
);
INSERT INTO analytics_worker_state(id) VALUES(true);
CREATE FUNCTION analytics_queue_turn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 INSERT INTO analytics_pending(request_id) VALUES(NEW.request_id)
 ON CONFLICT(request_id) DO UPDATE SET changed_at=clock_timestamp();
 RETURN NEW;
END $$;
CREATE TRIGGER analytics_turn_changed AFTER INSERT OR UPDATE ON chat_turns
 FOR EACH ROW EXECUTE FUNCTION analytics_queue_turn();
CREATE TRIGGER analytics_terminal_changed AFTER INSERT OR UPDATE ON chat_terminal_events
 FOR EACH ROW EXECUTE FUNCTION analytics_queue_turn();
CREATE TRIGGER analytics_call_changed AFTER INSERT OR UPDATE ON chat_model_calls
 FOR EACH ROW EXECUTE FUNCTION analytics_queue_turn();
CREATE TRIGGER analytics_evidence_changed AFTER INSERT OR UPDATE ON chat_used_evidence
 FOR EACH ROW EXECUTE FUNCTION analytics_queue_turn();
INSERT INTO analytics_pending(request_id) SELECT request_id FROM chat_turns;
