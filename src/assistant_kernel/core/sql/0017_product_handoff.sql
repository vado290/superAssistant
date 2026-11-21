-- A product run can end by transferring the work to its project PM.
ALTER TABLE core.runs DROP CONSTRAINT runs_status_check;
ALTER TABLE core.runs ADD CONSTRAINT runs_status_check CHECK (
    status IN ('queued','running','succeeded','failed','cancelled','reconciling')
    OR (status='handed_off' AND run_type='job' AND input->'spec'->>'type' IS NOT DISTINCT FROM 'agent'));
