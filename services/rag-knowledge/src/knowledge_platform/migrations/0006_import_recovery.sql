-- T06: durable recovery fences, bounded retry scheduling and UNKNOWN adjudication state.
ALTER TABLE knowledge_import_tasks
  ADD COLUMN next_run_at timestamptz,
  ADD COLUMN cancelled_at timestamptz,
  ADD COLUMN recovery_state text NOT NULL DEFAULT 'none';
CREATE INDEX knowledge_tasks_recovery ON knowledge_import_tasks(recovery_state,status,next_run_at,lease_expires_at,created_at);
CREATE INDEX knowledge_operations_reconcile ON knowledge_publish_operations(kb_id,state,created_at,id);
