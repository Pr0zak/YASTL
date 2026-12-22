"""Database schema definitions, migrations, and post-migration indexes.

Extracted from database.py to keep schema constants separate from
connection and query logic.
"""

# ---------------------------------------------------------------------------
# Schema definitions
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS libraries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    last_scanned_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS models (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    file_path TEXT NOT NULL UNIQUE,
    file_format TEXT NOT NULL,
    file_size INTEGER,
    vertex_count INTEGER,
    face_count INTEGER,
    dimensions_x REAL,
    dimensions_y REAL,
    dimensions_z REAL,
    thumbnail_path TEXT,
    thumbnail_mode TEXT,
    thumbnail_quality TEXT,
    thumbnail_generated_at TIMESTAMP,
    file_hash TEXT,
    file_mtime REAL DEFAULT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    library_id INTEGER REFERENCES libraries(id) ON DELETE SET NULL,
    zip_path TEXT,
    zip_entry TEXT,
    source_url TEXT,
    error_reason TEXT DEFAULT NULL,
    print_count INTEGER DEFAULT 0,
    last_printed_at TIMESTAMP DEFAULT NULL,
    license TEXT DEFAULT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    parent_id INTEGER REFERENCES categories(id),
    UNIQUE(name, parent_id)
);

CREATE TABLE IF NOT EXISTS model_categories (
    model_id INTEGER REFERENCES models(id) ON DELETE CASCADE,
    category_id INTEGER REFERENCES categories(id) ON DELETE CASCADE,
    PRIMARY KEY (model_id, category_id)
);

CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE
);

CREATE TABLE IF NOT EXISTS model_tags (
    model_id INTEGER REFERENCES models(id) ON DELETE CASCADE,
    tag_id INTEGER REFERENCES tags(id) ON DELETE CASCADE,
    source TEXT DEFAULT 'manual',
    PRIMARY KEY (model_id, tag_id)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS favorites (
    model_id INTEGER PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS collections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    color TEXT DEFAULT NULL,
    is_smart INTEGER DEFAULT 0,
    rules TEXT DEFAULT '{}',
    pinned INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS collection_models (
    collection_id INTEGER REFERENCES collections(id) ON DELETE CASCADE,
    model_id INTEGER REFERENCES models(id) ON DELETE CASCADE,
    position INTEGER DEFAULT 0,
    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (collection_id, model_id)
);

CREATE TABLE IF NOT EXISTS saved_searches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    query TEXT DEFAULT '',
    filters TEXT DEFAULT '{}',
    sort_by TEXT DEFAULT 'created_at',
    sort_order TEXT DEFAULT 'desc',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Filament spool inventory (print pipeline). Referenced by print_log.filament_id.
CREATE TABLE IF NOT EXISTS filaments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    brand TEXT DEFAULT '',
    material TEXT DEFAULT '',          -- PLA/PETG/ABS/TPU/resin…
    color_name TEXT DEFAULT '',
    color_hex TEXT DEFAULT '',         -- swatch in UI, e.g. #1a9e8f
    diameter REAL DEFAULT 1.75,
    spool_weight_g REAL,               -- full spool net weight (g)
    remaining_g REAL,                  -- decremented as prints log usage
    cost REAL,
    vendor TEXT DEFAULT '',
    purchased_at TIMESTAMP,
    notes TEXT DEFAULT '',
    status TEXT DEFAULT 'active',      -- active/empty/archived
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Finished-prints log: one row per print event (print pipeline). The
-- models.print_count / last_printed_at columns are kept as a denormalized
-- summary. filament_id links to the spool used (optional).
CREATE TABLE IF NOT EXISTS print_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model_id INTEGER REFERENCES models(id) ON DELETE CASCADE,
    printed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    quantity INTEGER DEFAULT 1,
    filament_id INTEGER REFERENCES filaments(id) ON DELETE SET NULL,
    grams_used REAL,                   -- total grams for this entry
    print_time_min INTEGER,
    location TEXT DEFAULT '',           -- where the printed object lives
    status TEXT DEFAULT 'kept',         -- kept/gifted/sold/failed/scrapped
    notes TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_print_log_model ON print_log(model_id);
CREATE INDEX IF NOT EXISTS idx_print_log_location ON print_log(location);

-- Print queue (print pipeline). status: queued/printing/done/failed. On a
-- transition to 'done' the app writes a print_log row + bumps print_count.
CREATE TABLE IF NOT EXISTS print_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model_id INTEGER REFERENCES models(id) ON DELETE CASCADE,
    status TEXT DEFAULT 'queued',
    position INTEGER DEFAULT 0,
    printer TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    finished_at TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_print_queue_status ON print_queue(status, position);

-- Semantic-search embeddings (AI Phase 1). One vector per model, stored as a
-- float32 BLOB; the web process keeps an in-memory numpy matrix for cosine
-- search. source_hash detects staleness; embed_model detects provider switches.
CREATE TABLE IF NOT EXISTS model_embeddings (
    model_id INTEGER PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
    embedding BLOB NOT NULL,
    dim INTEGER NOT NULL,
    embed_model TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_models_file_path ON models(file_path);
CREATE INDEX IF NOT EXISTS idx_models_file_hash ON models(file_hash);
CREATE INDEX IF NOT EXISTS idx_models_file_format ON models(file_format);
CREATE INDEX IF NOT EXISTS idx_models_library_id ON models(library_id);
CREATE INDEX IF NOT EXISTS idx_tags_name ON tags(name);
CREATE INDEX IF NOT EXISTS idx_collection_models_model ON collection_models(model_id);
CREATE INDEX IF NOT EXISTS idx_collection_models_position ON collection_models(collection_id, position);
CREATE INDEX IF NOT EXISTS idx_model_tags_tag ON model_tags(tag_id);
CREATE INDEX IF NOT EXISTS idx_model_categories_category ON model_categories(category_id);

-- Cache of zip entry listings so rescans skip re-reading unchanged
-- archives (mtime+size match) — a large win on NFS-mounted libraries.
CREATE TABLE IF NOT EXISTS zip_archives (
    zip_path TEXT PRIMARY KEY,
    mtime REAL,
    file_size INTEGER,
    entries TEXT
);
"""

# Indexes on migrated columns — created after migrations in init_db()
_POST_MIGRATION_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_models_status ON models(status)",
    "CREATE INDEX IF NOT EXISTS idx_models_zip_path ON models(zip_path)",
    # Composite (status, sort-column) indexes serve the main listing
    # query: WHERE status='active' ORDER BY <col> — without them every
    # page sorts the full table.
    "CREATE INDEX IF NOT EXISTS idx_models_status_updated ON models(status, updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_models_status_created ON models(status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_models_status_name ON models(status, name)",
    "CREATE INDEX IF NOT EXISTS idx_models_status_size ON models(status, file_size)",
    "CREATE INDEX IF NOT EXISTS idx_models_variant_group ON models(variant_group_id)",
]

MIGRATION_SQL = """
-- Add library_id column to models if it doesn't exist (migration for existing DBs)
ALTER TABLE models ADD COLUMN library_id INTEGER REFERENCES libraries(id) ON DELETE SET NULL;
"""

FTS_SCHEMA_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS models_fts USING fts5(
    name,
    description,
    tags,
    tokenize='porter unicode61'
);
"""

# Rebuild the whole FTS index from the models table. Used by the
# tags-column migration and available for manual reindex paths.
FTS_REBUILD_SQL = """
INSERT INTO models_fts(rowid, name, description, tags)
SELECT m.id, m.name, m.description,
       COALESCE((SELECT GROUP_CONCAT(t.name, ' ')
                 FROM tags t
                 JOIN model_tags mt ON mt.tag_id = t.id
                 WHERE mt.model_id = m.id), '')
FROM models m
"""
