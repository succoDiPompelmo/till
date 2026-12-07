-- Migration number: 0006 	 keep a single welfare account

INSERT OR IGNORE INTO accounts (name) VALUES ('Prima Welfare');
UPDATE expenses SET account = 'Prima Welfare' WHERE account = 'Company Welfare' COLLATE NOCASE;
DELETE FROM accounts WHERE name = 'Company Welfare';
