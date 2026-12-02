-- BFA's own database (bfa.design.md §6, §9).

CREATE TABLE IF NOT EXISTS devices (
    device_id  text PRIMARY KEY,
    name       text NOT NULL,
    site       text NOT NULL,
    status     text NOT NULL DEFAULT 'online' CHECK (status IN ('online', 'rebooting', 'offline'))
);

-- Which employees may act on which devices (stands in for AD group membership).
CREATE TABLE IF NOT EXISTS device_permissions (
    person_id  text NOT NULL,
    device_id  text NOT NULL REFERENCES devices (device_id),
    PRIMARY KEY (person_id, device_id)
);

CREATE TABLE IF NOT EXISTS operations (
    correlation_id  text PRIMARY KEY,          -- the MCP gateway's execution_id
    operation       text NOT NULL,
    resource_id     text NOT NULL,
    approver_id     text,
    status          text NOT NULL CHECK (status IN ('PROCESSING', 'SUCCEEDED', 'FAILED', 'UNKNOWN')),
    detail          text NOT NULL DEFAULT '',
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

-- One active operation per device. UNKNOWN keeps the device locked until a
-- person checks it (bfa.design.md §6).
CREATE UNIQUE INDEX IF NOT EXISTS one_active_operation_per_device
    ON operations (resource_id) WHERE status IN ('PROCESSING', 'UNKNOWN');

-- Jobs waiting to be published to the queue, saved in the same transaction
-- as the operation (outbox pattern).
CREATE TABLE IF NOT EXISTS outbox (
    id          bigserial PRIMARY KEY,
    stream      text NOT NULL,
    payload     jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    sent_at     timestamptz
);
CREATE INDEX IF NOT EXISTS outbox_unsent ON outbox (id) WHERE sent_at IS NULL;

-- PoC seed data.
INSERT INTO devices (device_id, name, site) VALUES
    ('R1', 'edge-router-1', 'lab'),
    ('R2', 'edge-router-2', 'lab'),
    ('R3', 'core-router-1', 'lab')
ON CONFLICT (device_id) DO NOTHING;

INSERT INTO device_permissions (person_id, device_id) VALUES
    ('11111111-0000-4000-8000-00000000a11c', 'R1'),  -- alice
    ('11111111-0000-4000-8000-00000000a11c', 'R2'),  -- alice
    ('22222222-0000-4000-8000-000000000b0b', 'R3')   -- bob
ON CONFLICT DO NOTHING;
