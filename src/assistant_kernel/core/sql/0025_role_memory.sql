-- Immutable content per proposal. Approval compares the previous accepted version.
CREATE TABLE core.role_memory_items (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id text NOT NULL REFERENCES core.projects,
    role_id text NOT NULL,
    memory_key text NOT NULL,
    body text NOT NULL,
    source_run uuid NOT NULL REFERENCES core.runs,
    previous_id uuid REFERENCES core.role_memory_items,
    state text NOT NULL DEFAULT 'candidate' CHECK (state IN ('candidate','approved','rejected','superseded','retired','obsolete')),
    action text NOT NULL CHECK (action IN ('save','retire')),
    decision_message uuid REFERENCES core.messages,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(source_run, role_id, memory_key)
);
CREATE UNIQUE INDEX role_memory_active ON core.role_memory_items(project_id,role_id,memory_key) WHERE state='approved';
