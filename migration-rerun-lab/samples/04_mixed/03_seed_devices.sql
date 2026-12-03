INSERT INTO device_ledger (device_id, asset_no) VALUES
    (1, 'A-1001'),
    (2, 'A-1002')
ON CONFLICT (device_id) DO NOTHING;
