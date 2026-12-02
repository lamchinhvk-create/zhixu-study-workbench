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

-- Credentials for this role are provisioned separately from the web application.
CREATE ROLE zhixu_audio_worker NOLOGIN;
GRANT zhixu_audio_worker TO postgres;
GRANT USAGE ON SCHEMA zhixu TO zhixu_audio_worker;

CREATE TABLE zhixu.transcription_jobs (
  id uuid PRIMARY KEY,
  owner_id uuid NOT NULL DEFAULT nullif(current_setting('zhixu.owner_id', true), '')::uuid,
  filename text NOT NULL,
  extension text NOT NULL CHECK (extension IN ('.mp3', '.m4a', '.wav')),
  size_bytes integer NOT NULL CHECK (size_bytes BETWEEN 1 AND 47185920),
  status text NOT NULL CHECK (status IN ('uploading', 'queued', 'processing', 'completed', 'failed')),
  created_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz,
  duration_seconds real,
  transcript text,
  segments jsonb,
  error_code text,
  attempts smallint NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 2),
  lease_id uuid,
  lease_until timestamptz,
  cleanup_at timestamptz
);

ALTER TABLE zhixu.transcription_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE zhixu.transcription_jobs FORCE ROW LEVEL SECURITY;
CREATE POLICY own_transcriptions ON zhixu.transcription_jobs TO zhixu_app
  USING (owner_id = nullif(current_setting('zhixu.owner_id', true), '')::uuid);
CREATE POLICY transcription_worker ON zhixu.transcription_jobs TO zhixu_audio_worker USING (true);
GRANT SELECT, INSERT ON zhixu.transcription_jobs TO zhixu_app;
GRANT UPDATE (status) ON zhixu.transcription_jobs TO zhixu_app;
GRANT SELECT, UPDATE, DELETE ON zhixu.transcription_jobs TO zhixu_audio_worker;

CREATE INDEX ON zhixu.transcription_jobs (owner_id, created_at DESC);
CREATE INDEX ON zhixu.transcription_jobs (created_at) WHERE status IN ('queued', 'processing');
CREATE INDEX ON zhixu.transcription_jobs (cleanup_at) WHERE cleanup_at IS NOT NULL;

INSERT INTO storage.buckets (id, name, public, file_size_limit)
VALUES ('zhixu-audio', 'zhixu-audio', false, 47185920);

CREATE POLICY zhixu_audio_owner_insert ON storage.objects FOR INSERT TO authenticated
WITH CHECK (
  bucket_id = 'zhixu-audio'
  AND (storage.foldername(name))[1] = (select auth.uid())::text
  AND (select auth.jwt()->'app_metadata'->'zhixu_invited') = 'true'::jsonb
);
CREATE POLICY zhixu_audio_read ON storage.objects FOR SELECT TO authenticated
USING (
  bucket_id = 'zhixu-audio'
  AND (
    ((storage.foldername(name))[1] = (select auth.uid())::text
      AND (select auth.jwt()->'app_metadata'->'zhixu_invited') = 'true'::jsonb)
    OR (select auth.jwt()->'app_metadata'->'zhixu_audio_worker') = 'true'::jsonb
  )
);
CREATE POLICY zhixu_audio_worker_delete ON storage.objects FOR DELETE TO authenticated
USING (
  bucket_id = 'zhixu-audio'
  AND (select auth.jwt()->'app_metadata'->'zhixu_audio_worker') = 'true'::jsonb
);

-- Cap any broader Storage policy that may exist in the same Supabase project.
CREATE POLICY zhixu_audio_private ON storage.objects AS RESTRICTIVE FOR ALL TO public
USING (
  bucket_id <> 'zhixu-audio'
  OR (select auth.jwt()->'app_metadata'->'zhixu_audio_worker') = 'true'::jsonb
  OR ((storage.foldername(name))[1] = (select auth.uid())::text
      AND (select auth.jwt()->'app_metadata'->'zhixu_invited') = 'true'::jsonb)
)
WITH CHECK (
  bucket_id <> 'zhixu-audio'
  OR ((storage.foldername(name))[1] = (select auth.uid())::text
      AND (select auth.jwt()->'app_metadata'->'zhixu_invited') = 'true'::jsonb)
);
CREATE POLICY zhixu_audio_no_update ON storage.objects AS RESTRICTIVE FOR UPDATE TO public
USING (bucket_id <> 'zhixu-audio') WITH CHECK (bucket_id <> 'zhixu-audio');
CREATE POLICY zhixu_audio_delete_worker_only ON storage.objects AS RESTRICTIVE FOR DELETE TO public
USING (
  bucket_id <> 'zhixu-audio'
  OR (select auth.jwt()->'app_metadata'->'zhixu_audio_worker') = 'true'::jsonb
);
