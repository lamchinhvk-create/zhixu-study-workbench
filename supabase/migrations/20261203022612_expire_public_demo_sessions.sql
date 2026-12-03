CREATE EXTENSION IF NOT EXISTS pg_cron WITH SCHEMA pg_catalog;

CREATE TABLE zhixu.demo_sessions (
  owner_id uuid PRIMARY KEY DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  expires_at timestamptz NOT NULL
);
CREATE INDEX demo_sessions_expiry_idx ON zhixu.demo_sessions (expires_at, owner_id);
ALTER TABLE zhixu.demo_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE zhixu.demo_sessions FORCE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE zhixu.demo_sessions FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT ON TABLE zhixu.demo_sessions TO zhixu_app;
CREATE POLICY read_own_demo_session ON zhixu.demo_sessions FOR SELECT TO zhixu_app
  USING (owner_id = nullif(current_setting('zhixu.owner_id', true), '')::uuid);
CREATE POLICY insert_own_demo_session ON zhixu.demo_sessions FOR INSERT TO zhixu_app
  WITH CHECK (owner_id = nullif(current_setting('zhixu.owner_id', true), '')::uuid);

-- The application creates new entries from the signed cookie's expiry. Legacy
-- file owners have no recorded expiry, so give those owners four hours from
-- discovery. Repeat discovery to catch sessions from the previous deployment.
CREATE FUNCTION zhixu.purge_expired_demo_sessions()
RETURNS integer
LANGUAGE plpgsql
SET search_path = ''
AS $cleanup$
DECLARE
  guest uuid;
  guest_table text;
  removed integer := 0;
BEGIN
  INSERT INTO zhixu.demo_sessions (owner_id, expires_at)
  SELECT f.owner_id, statement_timestamp() + interval '4 hours'
  FROM zhixu.demo_files AS f
  WHERE NOT EXISTS (SELECT 1 FROM zhixu.demo_sessions AS d WHERE d.owner_id = f.owner_id)
    AND NOT EXISTS (SELECT 1 FROM auth.users AS u WHERE u.id = f.owner_id)
  GROUP BY f.owner_id
  ORDER BY f.owner_id
  LIMIT 100
  ON CONFLICT (owner_id) DO NOTHING;

  FOR guest IN
    SELECT d.owner_id
    FROM zhixu.demo_sessions AS d
    WHERE d.expires_at <= statement_timestamp()
      AND NOT EXISTS (SELECT 1 FROM auth.users AS u WHERE u.id = d.owner_id)
    ORDER BY d.expires_at, d.owner_id
    LIMIT 50
    FOR UPDATE OF d SKIP LOCKED
  LOOP
    IF NOT pg_try_advisory_xact_lock(hashtextextended(guest::text, 1)) THEN
      CONTINUE;
    END IF;
    FOREACH guest_table IN ARRAY ARRAY[
      'demo_files', 'citations', 'messages', 'conversations', 'mindmap_nodes',
      'mindmaps', 'quiz_questions', 'quizzes', 'scholar_notes', 'chunks_fts', 'chunks',
      'chunk_source_snapshots', 'documents', 'knowledge_nodes', 'zones', 'paper_jobs', 'usage_logs'
    ] LOOP
      EXECUTE format('DELETE FROM zhixu.%I WHERE owner_id = $1', guest_table) USING guest;
    END LOOP;
    DELETE FROM zhixu.demo_sessions WHERE owner_id = guest;
    removed := removed + 1;
  END LOOP;
  RETURN removed;
END
$cleanup$;
REVOKE ALL ON FUNCTION zhixu.purge_expired_demo_sessions() FROM PUBLIC, anon, authenticated, zhixu_app;

SELECT cron.schedule(
  'zhixu-purge-expired-demo-sessions',
  '*/5 * * * *',
  'SELECT zhixu.purge_expired_demo_sessions()'
);
