-- UNIQUE (session_id, sequence) on events already creates this exact index.
DROP INDEX IF EXISTS idx_events_session
