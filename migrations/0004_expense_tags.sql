-- Migration number: 0004 	 add expense tags

ALTER TABLE expenses ADD COLUMN tags TEXT NOT NULL DEFAULT '[]';
