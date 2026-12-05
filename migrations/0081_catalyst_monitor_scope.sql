-- A frozen rule revision can share its predecessor's dates. Preserve original rowids
-- because latest reports at equal timestamps are ordered by rowid.
ALTER TABLE catalyst_monitor_index RENAME TO catalyst_monitor_before_scope;
ALTER TABLE catalyst_registry_index RENAME TO catalyst_registry_before_scope;
DROP INDEX idx_catalyst_company_window;

CREATE TABLE catalyst_registry_index (
    catalyst_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    thesis_id TEXT NOT NULL,
    catalyst_type TEXT NOT NULL,
    expected_from TEXT NOT NULL,
    expected_to TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('EXPECTED','CONFIRMED','MISSED','INVALIDATED','CLOSED')),
    object_hash TEXT NOT NULL,
    catalyst_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    scope_key TEXT NOT NULL DEFAULT 'RESEARCH_WATCHLIST'
);

CREATE INDEX idx_catalyst_company_window
ON catalyst_registry_index(company_id, expected_from, expected_to, catalyst_id);

CREATE TABLE catalyst_monitor_index (
    monitor_id TEXT PRIMARY KEY,
    catalyst_id TEXT NOT NULL REFERENCES catalyst_registry_index(catalyst_id),
    as_of TEXT NOT NULL,
    prior_status TEXT NOT NULL,
    evaluated_status TEXT NOT NULL,
    rerun_module_count INTEGER NOT NULL CHECK (rerun_module_count >= 0),
    object_hash TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(catalyst_id, as_of, input_hash)
);

INSERT INTO catalyst_registry_index (
    rowid,catalyst_id,company_id,thesis_id,catalyst_type,expected_from,expected_to,status,
    object_hash,catalyst_hash,created_at
)
SELECT rowid,catalyst_id,company_id,thesis_id,catalyst_type,expected_from,expected_to,status,
       object_hash,catalyst_hash,created_at
FROM catalyst_registry_before_scope;

INSERT INTO catalyst_monitor_index (
    rowid,monitor_id,catalyst_id,as_of,prior_status,evaluated_status,rerun_module_count,
    object_hash,input_hash,created_at
)
SELECT rowid,monitor_id,catalyst_id,as_of,prior_status,evaluated_status,rerun_module_count,
       object_hash,input_hash,created_at
FROM catalyst_monitor_before_scope;

DROP TABLE catalyst_monitor_before_scope;
DROP TABLE catalyst_registry_before_scope;

CREATE INDEX idx_catalyst_scoped_thesis
ON catalyst_registry_index(company_id, thesis_id, scope_key, status);
