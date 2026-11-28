-- Existing snapshots retain UNKNOWN; never relabel old SDK payloads as HTTP bytes.
ALTER TABLE source_snapshot_detail ADD COLUMN capture_representation TEXT NOT NULL
    DEFAULT 'UNKNOWN' CHECK (capture_representation IN (
        'UNKNOWN', 'HTTP_RESPONSE_BODY', 'RECORDED_RESPONSE_BODY',
        'SDK_NORMALIZED_OUTPUT', 'DERIVED_RECONSTRUCTION'
    ));
