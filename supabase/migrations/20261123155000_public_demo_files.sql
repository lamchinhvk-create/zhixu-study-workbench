CREATE TABLE zhixu.demo_files (
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  path text NOT NULL,
  content bytea NOT NULL CHECK (octet_length(content) <= 3900000),
  PRIMARY KEY (owner_id, path)
);

ALTER TABLE zhixu.demo_files ENABLE ROW LEVEL SECURITY;
ALTER TABLE zhixu.demo_files FORCE ROW LEVEL SECURITY;
CREATE POLICY own_rows ON zhixu.demo_files TO zhixu_app
  USING (owner_id = nullif(current_setting('zhixu.owner_id', true), '')::uuid);
GRANT SELECT, INSERT, UPDATE, DELETE ON zhixu.demo_files TO zhixu_app;
