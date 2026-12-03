-- An approved appointment belongs to one project and preserves its logical identity.
ALTER TABLE core.pilot_roles ADD COLUMN active boolean NOT NULL DEFAULT true,
    ADD COLUMN revision bigint NOT NULL DEFAULT 1,
    ADD COLUMN successor text,
    ADD COLUMN appointment jsonb NOT NULL DEFAULT '{}';
CREATE TABLE core.personnel_decisions (
    item_id uuid PRIMARY KEY, project_id text NOT NULL REFERENCES core.projects,
    approval_message uuid REFERENCES core.messages, approved boolean NOT NULL,
    proposal jsonb NOT NULL, decided_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE core.role_job_transfers (
    project_id text NOT NULL, job_id text NOT NULL, original_entry text NOT NULL,
    approved_spec jsonb NOT NULL, successor text NOT NULL, decision_id uuid NOT NULL REFERENCES core.personnel_decisions,
    PRIMARY KEY (project_id,job_id), FOREIGN KEY (project_id,successor) REFERENCES core.pilot_roles
);
CREATE TABLE core.role_transfers (
    project_id text NOT NULL, original_role text NOT NULL, work_id text NOT NULL,
    original_run uuid NOT NULL REFERENCES core.runs, successor text NOT NULL,
    decision_id uuid NOT NULL REFERENCES core.personnel_decisions,
    PRIMARY KEY (project_id,original_role,work_id,decision_id),
    FOREIGN KEY (project_id,successor) REFERENCES core.pilot_roles
);
