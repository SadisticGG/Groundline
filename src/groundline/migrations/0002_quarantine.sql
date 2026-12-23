-- Chunks that try to instruct the assistant are kept for the operator to see,
-- but never searched.
ALTER TABLE chunks ADD COLUMN quarantined boolean NOT NULL DEFAULT false;
