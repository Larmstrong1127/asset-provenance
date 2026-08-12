"""Single source of truth for the SQLite schema.

v1 deliberately has no migration machinery: the schema is created if absent and
otherwise assumed current. `SCHEMA_VERSION` is recorded so a future version can
tell what it is looking at.
"""

from __future__ import annotations

SCHEMA_VERSION = 1

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- One row per unique content hash. The hash IS the identity; paths are just the
-- most recent place those bytes were observed.
CREATE TABLE IF NOT EXISTS assets (
    hash             TEXT PRIMARY KEY,
    path             TEXT NOT NULL,
    size_bytes       INTEGER NOT NULL,
    media_type       TEXT NOT NULL,

    -- generation metadata (all nullable: not every asset is model-generated,
    -- and not every pipeline records every field)
    backend          TEXT,
    model            TEXT,
    prompt           TEXT,
    negative_prompt  TEXT,
    seed             INTEGER,
    sampler          TEXT,
    steps            INTEGER,
    cfg              REAL,
    checkpoint       TEXT,
    duration_s       REAL,
    created_at       TEXT,

    registered_at    TEXT NOT NULL,
    -- how the above metadata was obtained, e.g. 'cli', 'sidecar:persona_render'
    metadata_source  TEXT NOT NULL,
    -- arbitrary extra key/values as a JSON object
    extra            TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_assets_model      ON assets(model);
CREATE INDEX IF NOT EXISTS idx_assets_seed       ON assets(seed);
CREATE INDEX IF NOT EXISTS idx_assets_created_at ON assets(created_at);
CREATE INDEX IF NOT EXISTS idx_assets_backend    ON assets(backend);

-- Edges of the lineage DAG: child was produced from parent by `transform`.
CREATE TABLE IF NOT EXISTS derivations (
    parent_hash TEXT NOT NULL REFERENCES assets(hash) ON DELETE CASCADE,
    child_hash  TEXT NOT NULL REFERENCES assets(hash) ON DELETE CASCADE,
    transform   TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (parent_hash, child_hash, transform)
);

CREATE INDEX IF NOT EXISTS idx_deriv_parent ON derivations(parent_hash);
CREATE INDEX IF NOT EXISTS idx_deriv_child  ON derivations(child_hash);
"""
