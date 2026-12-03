-- Older enrollments are pinned on first verified use. Never adopt a mismatching draft.
ALTER TABLE core.pilot_roles ADD COLUMN approved_runtime jsonb;
