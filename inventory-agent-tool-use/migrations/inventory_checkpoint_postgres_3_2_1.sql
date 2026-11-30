-- langgraph-checkpoint-postgres 3.2.1, upstream migration versions 0 through 9.
-- Source: github.com/langchain-ai/langgraph/tree/checkpointpostgres%3D%3D3.2.1/libs/checkpoint-postgres
-- Schema qualification isolates the exercise. Indexes are built without CONCURRENTLY
-- because the tables are empty and Supabase applies the migration transactionally.
CREATE SCHEMA inventory_checkpoints;
REVOKE ALL ON SCHEMA inventory_checkpoints FROM PUBLIC, anon, authenticated, service_role;

-- 0
CREATE TABLE IF NOT EXISTS inventory_checkpoints.checkpoint_migrations (
    v INTEGER PRIMARY KEY
);
-- 1
CREATE TABLE IF NOT EXISTS inventory_checkpoints.checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    type TEXT,
    checkpoint JSONB NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}',
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);
-- 2
CREATE TABLE IF NOT EXISTS inventory_checkpoints.checkpoint_blobs (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL,
    version TEXT NOT NULL,
    type TEXT NOT NULL,
    blob BYTEA,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);
-- 3
CREATE TABLE IF NOT EXISTS inventory_checkpoints.checkpoint_writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    type TEXT,
    blob BYTEA NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);
-- 4
ALTER TABLE inventory_checkpoints.checkpoint_blobs ALTER COLUMN blob DROP not null;
-- 5: upstream version-preserving no-op.
SELECT 1;
-- 6–8
CREATE INDEX IF NOT EXISTS checkpoints_thread_id_idx ON inventory_checkpoints.checkpoints(thread_id);
CREATE INDEX IF NOT EXISTS checkpoint_blobs_thread_id_idx ON inventory_checkpoints.checkpoint_blobs(thread_id);
CREATE INDEX IF NOT EXISTS checkpoint_writes_thread_id_idx ON inventory_checkpoints.checkpoint_writes(thread_id);
-- 9
ALTER TABLE inventory_checkpoints.checkpoint_writes ADD COLUMN IF NOT EXISTS task_path TEXT NOT NULL DEFAULT '';

INSERT INTO inventory_checkpoints.checkpoint_migrations (v) SELECT generate_series(0, 9);

ALTER TABLE inventory_checkpoints.checkpoint_migrations ENABLE ROW LEVEL SECURITY;
ALTER TABLE inventory_checkpoints.checkpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE inventory_checkpoints.checkpoint_blobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE inventory_checkpoints.checkpoint_writes ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON ALL TABLES IN SCHEMA inventory_checkpoints FROM PUBLIC, anon, authenticated, service_role;
