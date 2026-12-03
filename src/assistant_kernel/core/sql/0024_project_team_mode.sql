-- Keep enrollment and accepted work when an operator switches execution back to PM.
ALTER TABLE core.pilot_threads ADD COLUMN dispatch_mode text NOT NULL DEFAULT 'team'
    CHECK (dispatch_mode IN ('team','draining','legacy'));
