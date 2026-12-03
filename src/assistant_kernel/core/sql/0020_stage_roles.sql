-- Enroll explicitly at a task boundary after installing the five role configurations.
ALTER TABLE core.pilot_threads ADD COLUMN stage_roles boolean NOT NULL DEFAULT false,
    ADD CHECK (NOT stage_roles OR role_delivery);
