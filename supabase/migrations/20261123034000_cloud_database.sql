-- The runtime identity receives only row-scoped data access. Create its login
-- password separately and configure the transaction pooler in Vercel.
CREATE ROLE zhixu_app NOLOGIN;
GRANT zhixu_app TO postgres;
CREATE SCHEMA zhixu;
REVOKE ALL ON SCHEMA zhixu FROM PUBLIC, anon, authenticated;
GRANT USAGE ON SCHEMA zhixu TO zhixu_app;
SET LOCAL search_path TO zhixu, pg_catalog;

CREATE TABLE zones (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  UNIQUE (owner_id, id),
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  UNIQUE (owner_id, name),
  created_at TEXT NOT NULL
);
CREATE TABLE knowledge_nodes (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  UNIQUE (owner_id, id),
  id TEXT PRIMARY KEY,
  zone_id TEXT NOT NULL,
  parent_id TEXT,
  name TEXT NOT NULL,
  sort_order INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE documents (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  UNIQUE (owner_id, id),
  id TEXT PRIMARY KEY,
  zone_id TEXT NOT NULL,
  node_id TEXT,
  filename TEXT NOT NULL,
  ext TEXT NOT NULL,
  size INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  status TEXT NOT NULL,
  error TEXT,
  warning TEXT,
  page_count INTEGER,
  chunk_count INTEGER,
  page_index_version INTEGER NOT NULL DEFAULT 0,
  quality REAL NOT NULL DEFAULT 1.0,
  quality_note TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE chunks (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  id TEXT PRIMARY KEY,
  document_id TEXT NOT NULL,
  zone_id TEXT NOT NULL,
  ordinal INTEGER NOT NULL,
  heading_path TEXT,
  page INTEGER,
  text TEXT NOT NULL,
  text_sha256 TEXT NOT NULL
);
CREATE TABLE chunk_source_snapshots (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  id TEXT PRIMARY KEY,
  document_id TEXT NOT NULL,
  FOREIGN KEY (owner_id, document_id) REFERENCES documents(owner_id, id) ON DELETE CASCADE,
  heading_path TEXT,
  page INTEGER,
  text TEXT NOT NULL,
  text_sha256 TEXT NOT NULL
);
CREATE VIEW chunk_sources WITH (security_invoker = true) AS
  SELECT id, document_id, heading_path, page, text, text_sha256, 0 AS archived FROM chunks
  UNION ALL
  SELECT id, document_id, heading_path, page, text, text_sha256, 1 AS archived FROM chunk_source_snapshots;
CREATE TABLE conversations (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  id TEXT PRIMARY KEY,
  zone_id TEXT NOT NULL,
  node_id TEXT,
  title TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE messages (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  rowid bigint GENERATED ALWAYS AS IDENTITY,
  id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL,
  role TEXT NOT NULL,
  content TEXT NOT NULL,
  status TEXT NOT NULL,
  retrieved_pages TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL
);
CREATE TABLE citations (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  rowid bigint GENERATED ALWAYS AS IDENTITY,
  id TEXT PRIMARY KEY,
  message_id TEXT NOT NULL,
  chunk_id TEXT NOT NULL,
  document_id TEXT NOT NULL,
  page INTEGER,
  heading_path TEXT,
  snippet TEXT,
  text_hash TEXT
);
CREATE TABLE mindmaps (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  id TEXT PRIMARY KEY,
  zone_id TEXT NOT NULL,
  title TEXT NOT NULL,
  mode TEXT NOT NULL,
  generated_by TEXT,
  theme TEXT NOT NULL DEFAULT 'fresh',
  layout_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE mindmap_nodes (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  rowid bigint GENERATED ALWAYS AS IDENTITY,
  id TEXT PRIMARY KEY,
  mindmap_id TEXT NOT NULL,
  node_key TEXT NOT NULL,
  parent_key TEXT,
  title TEXT NOT NULL,
  note TEXT,
  source_document_id TEXT,
  source_chunk_ids TEXT,
  origin TEXT NOT NULL,
  unverified INTEGER NOT NULL DEFAULT 0,
  shape TEXT NOT NULL DEFAULT 'roundrect',
  pos_x REAL,
  pos_y REAL,
  updated_at TEXT NOT NULL
);
CREATE TABLE scholar_notes (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  rowid bigint GENERATED ALWAYS AS IDENTITY,
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  style TEXT NOT NULL CHECK (style IN ('paper', 'journal')),
  zone_id TEXT,
  FOREIGN KEY (owner_id, zone_id) REFERENCES zones(owner_id, id) ON DELETE SET NULL (zone_id),
  node_id TEXT,
  FOREIGN KEY (owner_id, node_id) REFERENCES knowledge_nodes(owner_id, id) ON DELETE SET NULL (node_id),
  sources TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE quizzes (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  id TEXT PRIMARY KEY,
  zone_id TEXT NOT NULL,
  mindmap_id TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE quiz_questions (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  id TEXT PRIMARY KEY,
  quiz_id TEXT NOT NULL,
  idx INTEGER NOT NULL,
  type TEXT NOT NULL,
  stem TEXT NOT NULL,
  options TEXT,
  answer TEXT NOT NULL,
  explanation TEXT NOT NULL,
  citations TEXT NOT NULL,
  latex TEXT
);
CREATE TABLE paper_jobs (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  id TEXT PRIMARY KEY,
  filename TEXT NOT NULL,
  original_path TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  profile_digest TEXT,
  status TEXT NOT NULL,
  issues TEXT,
  operations TEXT,
  checks TEXT,
  corrected_docx TEXT,
  corrected_pdf TEXT,
  report_pdf TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE usage_logs (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  kind TEXT NOT NULL,
  model TEXT,
  prompt_tokens INTEGER,
  completion_tokens INTEGER,
  latency_ms INTEGER,
  ok INTEGER NOT NULL,
  error TEXT,
  skill_name TEXT,
  skill_sha256 TEXT
);
CREATE TABLE settings (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  key TEXT NOT NULL,
  value TEXT NOT NULL,
  PRIMARY KEY (owner_id, key)
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(document_id);
CREATE INDEX IF NOT EXISTS idx_chunks_zone ON chunks(zone_id);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id);
CREATE INDEX IF NOT EXISTS idx_citations_msg ON citations(message_id);
CREATE INDEX IF NOT EXISTS idx_documents_zone ON documents(zone_id);
CREATE INDEX IF NOT EXISTS idx_documents_sha ON documents(sha256);
CREATE INDEX IF NOT EXISTS idx_chunk_source_snapshots_document ON chunk_source_snapshots(document_id);
CREATE INDEX IF NOT EXISTS idx_mindmap_nodes_map ON mindmap_nodes(mindmap_id);
CREATE INDEX IF NOT EXISTS idx_nodes_zone ON knowledge_nodes(zone_id);
CREATE INDEX IF NOT EXISTS idx_nodes_parent ON knowledge_nodes(parent_id);

CREATE TABLE chunks_fts (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  chunk_id text NOT NULL,
  text_bigram text NOT NULL,
  search_vector tsvector GENERATED ALWAYS AS (to_tsvector('simple', text_bigram)) STORED,
  PRIMARY KEY (owner_id, chunk_id)
);
CREATE INDEX idx_chunks_fts_search ON chunks_fts USING gin(search_vector);
CREATE INDEX idx_documents_node ON documents(node_id);
CREATE INDEX idx_conversations_zone ON conversations(zone_id);

DO $migration$
DECLARE
  table_name text;
BEGIN
  FOREACH table_name IN ARRAY ARRAY[
    'zones', 'knowledge_nodes', 'documents', 'chunks',
    'chunk_source_snapshots', 'conversations', 'messages', 'citations',
    'mindmaps', 'mindmap_nodes', 'scholar_notes', 'quizzes',
    'quiz_questions', 'paper_jobs', 'usage_logs', 'settings',
    'chunks_fts'
  ] LOOP
    EXECUTE format('ALTER TABLE zhixu.%I ENABLE ROW LEVEL SECURITY', table_name);
    EXECUTE format('ALTER TABLE zhixu.%I FORCE ROW LEVEL SECURITY', table_name);
    EXECUTE format(
      'CREATE POLICY own_rows ON zhixu.%I TO zhixu_app USING
      (owner_id = nullif(current_setting(''zhixu.owner_id'', true), '''')::uuid)',
      table_name
    );
    EXECUTE format('CREATE INDEX ON zhixu.%I (owner_id)', table_name);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON zhixu.%I TO zhixu_app', table_name);
  END LOOP;
END
$migration$;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA zhixu TO zhixu_app;
GRANT SELECT ON zhixu.chunk_sources TO zhixu_app;
