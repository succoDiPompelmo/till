-- Provenance for the one-time Firefly migration.
ALTER TABLE expenses ADD COLUMN firefly_key TEXT;
ALTER TABLE account_funds ADD COLUMN firefly_key TEXT;
ALTER TABLE transfers ADD COLUMN firefly_key TEXT;

CREATE UNIQUE INDEX idx_expenses_firefly_key ON expenses (firefly_key);
CREATE UNIQUE INDEX idx_account_funds_firefly_key ON account_funds (firefly_key);
CREATE UNIQUE INDEX idx_transfers_firefly_key ON transfers (firefly_key);

CREATE TABLE firefly_imports (
    source_key TEXT PRIMARY KEY,
    transaction_type TEXT NOT NULL,
    data TEXT NOT NULL CHECK (json_valid(data))
);

CREATE TABLE firefly_import_run (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    source_digest TEXT NOT NULL,
    snapshot_matches INTEGER NOT NULL CHECK (snapshot_matches = 1),
    payload TEXT NOT NULL CHECK (json_valid(payload))
);

-- One INSERT and its trigger are one SQLite statement, including the ledger reset.
CREATE TRIGGER apply_firefly_import AFTER INSERT ON firefly_import_run
BEGIN
    DELETE FROM account_funds;
    DELETE FROM transfers;

    INSERT INTO accounts (name)
        SELECT value FROM json_each(NEW.payload, '$.accounts') WHERE 1
        ON CONFLICT(name) DO NOTHING;

    INSERT INTO firefly_imports (source_key, transaction_type, data)
        SELECT json_extract(value, '$.key'), json_extract(value, '$.type'),
               json_extract(value, '$.original')
        FROM json_each(NEW.payload, '$.rows');

    UPDATE expenses
    SET firefly_key = (
        SELECT json_extract(value, '$.key') FROM json_each(NEW.payload, '$.rows')
        WHERE json_extract(value, '$.existing_id') = expenses.id
    )
    WHERE id IN (
        SELECT json_extract(value, '$.existing_id') FROM json_each(NEW.payload, '$.rows')
        WHERE json_extract(value, '$.existing_id') IS NOT NULL
    );

    INSERT INTO expenses (amount_cents, currency, description, merchant, tags, category, account, source, spent_at, firefly_key)
        SELECT json_extract(value, '$.amount_cents'), json_extract(value, '$.currency'),
               json_extract(value, '$.description'), json_extract(value, '$.counterparty'),
               json_extract(value, '$.tags'), json_extract(value, '$.category'),
               json_extract(value, '$.source'), COALESCE(json_extract(value, '$.origin'), 'firefly'), json_extract(value, '$.date'),
               json_extract(value, '$.key')
        FROM json_each(NEW.payload, '$.rows')
        WHERE json_extract(value, '$.type') = 'Withdrawal' AND json_extract(value, '$.existing_id') IS NULL;

    INSERT INTO account_funds (account, amount_cents, currency, kind, description, created_at, firefly_key)
        SELECT json_extract(value, '$.destination'), json_extract(value, '$.amount_cents'),
               json_extract(value, '$.currency'),
               CASE json_extract(value, '$.type') WHEN 'Opening balance' THEN 'opening' ELSE 'income' END,
               json_extract(value, '$.description'), json_extract(value, '$.date'), json_extract(value, '$.key')
        FROM json_each(NEW.payload, '$.rows')
        WHERE json_extract(value, '$.type') IN ('Opening balance', 'Deposit');

    INSERT INTO account_funds (account, amount_cents, currency, kind, created_at)
        SELECT json_extract(value, '$.account'), 0, json_extract(value, '$.currency'),
               'opening', json_extract(value, '$.date')
        FROM json_each(NEW.payload, '$.zero_openings');

    INSERT INTO transfers (from_account, to_account, amount_cents, currency, description, transferred_at, firefly_key)
        SELECT json_extract(value, '$.source'), json_extract(value, '$.destination'),
               json_extract(value, '$.amount_cents'), json_extract(value, '$.currency'),
               json_extract(value, '$.description'), json_extract(value, '$.date'), json_extract(value, '$.key')
        FROM json_each(NEW.payload, '$.rows') WHERE json_extract(value, '$.type') = 'Transfer';

    UPDATE firefly_import_run SET payload = '{}' WHERE id = NEW.id;
END;
