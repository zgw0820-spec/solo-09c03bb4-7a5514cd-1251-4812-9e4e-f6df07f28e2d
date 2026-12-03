CREATE TABLE IF NOT EXISTS device_ledger (
    device_id  serial PRIMARY KEY,
    asset_no   text NOT NULL,
    status     text NOT NULL DEFAULT 'in_service',
    updated_at timestamptz NOT NULL DEFAULT now()
);
