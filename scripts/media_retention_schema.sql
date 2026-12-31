CREATE TABLE IF NOT EXISTS media_retention_intents(
 user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 kind TEXT NOT NULL CHECK(kind IN ('video','photo','story')),
 creation_id UUID NOT NULL,
 object_key TEXT NOT NULL UNIQUE,
 size_bytes BIGINT NOT NULL CHECK(size_bytes>0),
 sha256 TEXT NOT NULL CHECK(sha256 ~ '^[a-f0-9]{64}$'),
 etag TEXT NOT NULL CHECK(length(etag)>0),
 confirmed_at TIMESTAMPTZ NOT NULL,
 delete_after TIMESTAMPTZ NOT NULL CHECK(delete_after=confirmed_at+INTERVAL '96 hours'),
 state TEXT NOT NULL CHECK(state IN ('scheduled','cancelled','deleting','purged','blocked')),
 hold_until TIMESTAMPTZ,
 PRIMARY KEY(user_id,kind,creation_id)
);
CREATE TABLE IF NOT EXISTS media_retention_receipts(
 id UUID PRIMARY KEY,user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 kind TEXT NOT NULL CHECK(kind IN ('video','photo','story')),creation_id UUID NOT NULL,
 FOREIGN KEY(user_id,kind,creation_id) REFERENCES media_retention_intents(user_id,kind,creation_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS media_retention_due_idx ON media_retention_intents(delete_after) WHERE state IN ('scheduled','deleting');
ALTER TABLE media_retention_intents ENABLE ROW LEVEL SECURITY;
ALTER TABLE media_retention_receipts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON media_retention_intents,media_retention_receipts FROM PUBLIC;
DO $$ BEGIN
 IF EXISTS(SELECT 1 FROM pg_roles WHERE rolname='anon') THEN
  REVOKE ALL ON media_retention_intents,media_retention_receipts FROM anon;
 END IF;
 IF EXISTS(SELECT 1 FROM pg_roles WHERE rolname='authenticated') THEN
  REVOKE ALL ON media_retention_intents,media_retention_receipts FROM authenticated;
 END IF;
END $$;
-- Production runtime has no schema DDL privileges and does not bypass RLS.
-- Only the server's existing authenticated API/worker role can access these
-- two internal tables. End-user roles receive no privileges or policy.
GRANT SELECT, INSERT, UPDATE ON public.media_retention_intents TO nene_api;
GRANT SELECT, INSERT ON public.media_retention_receipts TO nene_api;
CREATE POLICY backend_data_access ON public.media_retention_intents FOR ALL TO nene_api USING (true) WITH CHECK (true);
CREATE POLICY backend_data_access ON public.media_retention_receipts FOR ALL TO nene_api USING (true) WITH CHECK (true);
