CREATE TABLE zhixu.feedback (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  request_id uuid NOT NULL,
  message text NOT NULL CHECK (char_length(message) BETWEEN 1 AND 4000),
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (owner_id, request_id)
);

ALTER TABLE zhixu.feedback ENABLE ROW LEVEL SECURITY;
ALTER TABLE zhixu.feedback FORCE ROW LEVEL SECURITY;
CREATE POLICY own_feedback ON zhixu.feedback TO zhixu_app
  USING (owner_id = nullif(current_setting('zhixu.owner_id', true), '')::uuid);
GRANT INSERT, SELECT ON zhixu.feedback TO zhixu_app;
