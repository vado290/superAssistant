-- Existing tasks retain their original semantics; no implicit project opt-in.
ALTER TABLE core.tasks ADD COLUMN execution_mode text NOT NULL DEFAULT 'standard';
ALTER TABLE core.tasks ADD CONSTRAINT tasks_execution_mode_check CHECK (
    execution_mode = 'standard' OR
    (execution_mode = 'operation' AND kind = 'delivery' AND track = 'quick' AND source_message_id IS NOT NULL));
