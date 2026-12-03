-- Evidence for native writers in a grant-managed pilot workspace.
CREATE TABLE core.pilot_writers (
 run_id uuid PRIMARY KEY REFERENCES core.runs,
 project_id text NOT NULL REFERENCES core.pilot_threads,
 generation bigint NOT NULL, token uuid NOT NULL, grant_id uuid NOT NULL,
 root text NOT NULL, baseline jsonb NOT NULL,
 pgid integer, start_ticks bigint,
 revoked boolean NOT NULL DEFAULT false, evidence jsonb, released_at timestamptz
);
CREATE INDEX pilot_writers_scope ON core.pilot_writers(project_id, root);
