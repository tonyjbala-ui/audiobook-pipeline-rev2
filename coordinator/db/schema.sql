CREATE TABLE IF NOT EXISTS schema_version (
    version integer PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS nodes (
    node_id text PRIMARY KEY,
    display_name text NOT NULL DEFAULT '',
    state text NOT NULL,
    key_hash text,
    previous_key_hash text,
    previous_key_expires_at timestamptz,
    allowed_queues text[] NOT NULL,
    effective_queues text[] NOT NULL DEFAULT '{}',
    hardware jsonb,
    working_hours jsonb,
    mode text NOT NULL DEFAULT 'production',
    last_heartbeat_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- #327: coordinator-authoritative LLM endpoints. Persisted so registrations
-- survive a coordinator restart; the full config (including api_key) is only
-- handed to an authenticated worker on job claim, never on public reads.
CREATE TABLE IF NOT EXISTS llm_endpoints (
    endpoint_id text PRIMARY KEY,
    base_url text NOT NULL,
    api_key text NOT NULL DEFAULT '',
    model text NOT NULL DEFAULT '',
    reasoning_effort text NOT NULL DEFAULT '',
    timeout_seconds integer NOT NULL DEFAULT 120,
    slots integer NOT NULL DEFAULT 0,
    retry_budget_seconds integer NOT NULL DEFAULT 600,
    is_default boolean NOT NULL DEFAULT false,
    available boolean NOT NULL DEFAULT false,
    status text NOT NULL DEFAULT 'pending',
    last_error text NOT NULL DEFAULT '',
    last_checked_at timestamptz,
    extra jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS nodes_key_hash_idx ON nodes (key_hash);
CREATE INDEX IF NOT EXISTS nodes_previous_key_hash_idx ON nodes (previous_key_hash);

CREATE TABLE IF NOT EXISTS probes (
    probe_id uuid PRIMARY KEY,
    node_id text NOT NULL REFERENCES nodes (node_id),
    worker_type text NOT NULL,
    status text NOT NULL,
    worker_id uuid,
    detail text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS workers (
    worker_id uuid PRIMARY KEY,
    node_id text NOT NULL REFERENCES nodes (node_id),
    worker_type text NOT NULL,
    status text NOT NULL,
    probe boolean NOT NULL DEFAULT false,
    probe_id uuid,
    current_job text,
    last_heartbeat_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id uuid PRIMARY KEY,
    type text NOT NULL,
    status text NOT NULL,
    -- #106: the principal whose key submitted the job ("operator" or "agent").
    owner text,
    -- #107: operator-only routing pin and forward-compatible constraint bypass.
    target_worker text,
    bypass_constraints jsonb,
    input_format text,
    input_url text,
    package_url text,
    output_url text,
    metadata jsonb,
    llm jsonb,
    prep jsonb,
    convert jsonb,
    progress jsonb,
    error text,
    retry_count integer NOT NULL DEFAULT 0,
    debug boolean NOT NULL DEFAULT false,
    debug_prefix text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS jobs_status_idx ON jobs (status);
CREATE INDEX IF NOT EXISTS jobs_created_at_idx ON jobs (created_at DESC);

-- #106: one row per uploaded source, attributed to the submitting principal.
CREATE TABLE IF NOT EXISTS uploads (
    id uuid PRIMARY KEY,
    owner text NOT NULL,
    filename text NOT NULL,
    size_bytes bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS uploads_owner_idx ON uploads (owner);

-- Existing deployments predate the owner column; CREATE TABLE IF NOT EXISTS
-- does not alter them, so add it idempotently on every schema apply.
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS owner text;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS target_worker text;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS bypass_constraints jsonb;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS debug boolean NOT NULL DEFAULT false;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS llm jsonb;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS debug_prefix text;
ALTER TABLE nodes ADD COLUMN IF NOT EXISTS mode text NOT NULL DEFAULT 'production';

-- #125: durable claim binding a job to the node/worker that claimed it.
-- One active claim per job; re-claiming overwrites the row, which is how a
-- reclaimed job rejects the old claimant's token.
CREATE TABLE IF NOT EXISTS job_claims (
    job_id uuid PRIMARY KEY REFERENCES jobs (job_id) ON DELETE CASCADE,
    node_id text NOT NULL REFERENCES nodes (node_id),
    worker_id uuid NOT NULL,
    worker_type text NOT NULL,
    token_hash text NOT NULL,
    attempt integer NOT NULL,
    lease_expires_at timestamptz NOT NULL,
    claimed_at timestamptz NOT NULL DEFAULT now(),
    renewed_at timestamptz
);

CREATE INDEX IF NOT EXISTS job_claims_lease_idx ON job_claims (lease_expires_at);

-- #180: append-only attempt history for worker attribution. One row per claim;
-- rows survive claim rotation, retries, and completion. Durations are integer
-- milliseconds (NULL until the worker reports them).
-- outcome: claimed | in_progress | completed | failed | cancelled | abandoned
CREATE TABLE IF NOT EXISTS job_attempts (
    job_id uuid NOT NULL REFERENCES jobs (job_id) ON DELETE CASCADE,
    attempt integer NOT NULL,
    node_id text NOT NULL,
    worker_id uuid NOT NULL,
    worker_type text NOT NULL,
    claimed_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz,
    outcome text NOT NULL DEFAULT 'claimed',
    parse_ms integer CHECK (parse_ms IS NULL OR parse_ms >= 0),
    analyze_ms integer CHECK (analyze_ms IS NULL OR analyze_ms >= 0),
    convert_ms integer CHECK (convert_ms IS NULL OR convert_ms >= 0),
    -- #317: worker-declared failure classification, set when the attempt fails.
    retryable boolean,
    error_code text,
    PRIMARY KEY (job_id, attempt)
);

-- #317: existing deployments predate the columns above; add idempotently.
ALTER TABLE job_attempts ADD COLUMN IF NOT EXISTS retryable boolean;
ALTER TABLE job_attempts ADD COLUMN IF NOT EXISTS error_code text;

CREATE INDEX IF NOT EXISTS job_attempts_worker_idx ON job_attempts (worker_id);

INSERT INTO schema_version (version) VALUES (1) ON CONFLICT DO NOTHING;
INSERT INTO schema_version (version) VALUES (2) ON CONFLICT DO NOTHING;
INSERT INTO schema_version (version) VALUES (3) ON CONFLICT DO NOTHING;
INSERT INTO schema_version (version) VALUES (4) ON CONFLICT DO NOTHING;
