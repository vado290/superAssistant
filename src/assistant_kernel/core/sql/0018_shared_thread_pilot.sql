-- Opt-in records for isolated project-thread trials. No project is enrolled by migration.
CREATE TABLE core.pilot_threads (
    project_id text PRIMARY KEY REFERENCES core.projects,
    generation bigint NOT NULL DEFAULT 1 CHECK (generation > 0),
    shared_scope text NOT NULL CHECK (length(trim(shared_scope)) > 0),
    public_background text NOT NULL,
    native_id text,
    holder uuid REFERENCES core.runs,
    holder_token uuid,
    paused boolean NOT NULL DEFAULT false,
    CHECK ((holder IS NULL) = (holder_token IS NULL))
);
CREATE TABLE core.pilot_roles (
    project_id text NOT NULL REFERENCES core.pilot_threads,
    role_id text NOT NULL CHECK (role_id <> 'supervisor'),
    config_sha256 text NOT NULL CHECK (config_sha256 ~ '^[0-9a-f]{64}$'),
    logical_session uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    PRIMARY KEY (project_id, role_id)
);
CREATE TABLE core.pilot_role_work (
    project_id text NOT NULL,
    role_id text NOT NULL,
    work_id text NOT NULL,
    accepted_run uuid NOT NULL REFERENCES core.runs,
    receipt jsonb NOT NULL,
    PRIMARY KEY (project_id, role_id, work_id),
    FOREIGN KEY (project_id, role_id) REFERENCES core.pilot_roles
);
