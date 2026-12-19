CREATE TABLE IF NOT EXISTS memory_bridge_admissions (
    memory_id UUID PRIMARY KEY REFERENCES memory_items(id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    item_updated_at TIMESTAMPTZ NOT NULL,
    item_digest TEXT NOT NULL CHECK (item_digest ~ '^[0-9a-f]{64}$'),
    restriction_state TEXT NOT NULL CHECK (restriction_state IN ('unclassified', 'restricted')),
    UNIQUE (owner_id, request_id)
);

CREATE TABLE IF NOT EXISTS memory_bridge_requests (
    owner_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    memory_id UUID NOT NULL REFERENCES memory_items(id) ON DELETE CASCADE,
    item_digest TEXT NOT NULL CHECK (item_digest ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (owner_id, request_id)
);
