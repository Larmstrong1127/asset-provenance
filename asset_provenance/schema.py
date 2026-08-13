"""Single source of truth for the SQLite schema.

The schema is created if absent. Changes since v1 are applied by
:func:`migrate`, which is additive-only: it adds nullable columns that are
missing and never drops or rewrites anything. A v1 database written before
C2PA reading existed keeps opening, and reports ``NULL`` -- meaning *never
scanned*, which is not the same as *no manifest* -- for every C2PA column.
`SCHEMA_VERSION` records what the file has been brought up to.
"""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 2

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

    -- C2PA / Content Credentials read off the file's own bytes. NULL means the
    -- file was never scanned; 0 means scanned and no manifest found.
    -- c2pa_signature_validated is ALWAYS NULL: this project reads manifests, it
    -- does not verify signatures, and it will not record a value that could be
    -- mistaken for verification.
    c2pa_present             INTEGER,
    c2pa_claim_generator     TEXT,
    c2pa_producer            TEXT,
    c2pa_assertions          TEXT,
    c2pa_signature_present   INTEGER,
    c2pa_signature_validated INTEGER,
    c2pa_error               TEXT,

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

# Columns added after v1. Applied by `migrate` to databases that predate them.
ADDED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("c2pa_present", "INTEGER"),
    ("c2pa_claim_generator", "TEXT"),
    ("c2pa_producer", "TEXT"),
    ("c2pa_assertions", "TEXT"),
    ("c2pa_signature_present", "INTEGER"),
    ("c2pa_signature_validated", "INTEGER"),
    ("c2pa_error", "TEXT"),
)


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Bring an existing database up to `SCHEMA_VERSION`, returning what changed.

    Additive only, and idempotent. `ALTER TABLE ... ADD COLUMN` with a nullable
    column is an O(1) metadata edit in SQLite, so this stays instant on a
    registry with millions of rows.
    """
    existing = {str(row[1]) for row in conn.execute("PRAGMA table_info(assets)")}
    applied: list[str] = []
    for name, sql_type in ADDED_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE assets ADD COLUMN {name} {sql_type}")
            applied.append(name)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES ('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()
    return applied
