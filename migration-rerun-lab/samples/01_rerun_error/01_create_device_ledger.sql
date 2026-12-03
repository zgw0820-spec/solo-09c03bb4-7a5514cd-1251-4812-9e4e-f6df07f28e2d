CREATE TABLE device_ledger (
    device_id    serial PRIMARY KEY,
    asset_no     text NOT NULL,
    model        text NOT NULL,
    installed_on date NOT NULL DEFAULT current_date
);
