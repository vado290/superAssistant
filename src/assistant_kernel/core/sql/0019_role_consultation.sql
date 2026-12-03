ALTER TABLE core.pilot_threads ADD COLUMN role_delivery boolean NOT NULL DEFAULT false;
-- Explicitly enrolled projects only. An employee consultation has no task cursor.
ALTER TABLE core.runs DROP CONSTRAINT runs_run_type_check;
ALTER TABLE core.runs ADD CONSTRAINT runs_run_type_check CHECK
    (run_type IN ('pm_turn','supervisor','validation','publish','python','bootstrap','triage','job','role_turn'));
