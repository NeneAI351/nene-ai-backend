CREATE TABLE IF NOT EXISTS movie_assembly_jobs (
 movie_id uuid PRIMARY KEY, owner_id uuid NOT NULL,
 FOREIGN KEY(movie_id,owner_id) REFERENCES movie_studio_movies(id,user_id) ON DELETE RESTRICT,
 source_manifest jsonb NOT NULL,
 source_fingerprint text NOT NULL CHECK (source_fingerprint ~ '^[a-f0-9]{64}$'),
 state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','running','succeeded','failed','cancelled')),
 attempts integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 3),
 token uuid, lease_until timestamptz, eligible_at timestamptz NOT NULL DEFAULT now(),
 created_at timestamptz NOT NULL DEFAULT now(), cancelled boolean NOT NULL DEFAULT false, result_manifest jsonb,
 CHECK ((state='running')=(token IS NOT NULL AND lease_until IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS movie_assembly_jobs_ready_idx ON movie_assembly_jobs(state,eligible_at,created_at);
CREATE UNIQUE INDEX IF NOT EXISTS movie_assembly_jobs_active_owner ON movie_assembly_jobs(owner_id) WHERE state IN ('queued','running');
ALTER TABLE movie_assembly_jobs ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON movie_assembly_jobs FROM PUBLIC;
DO $$ BEGIN
IF EXISTS (SELECT FROM pg_roles WHERE rolname='anon') THEN REVOKE ALL ON movie_assembly_jobs FROM anon; END IF;
IF EXISTS (SELECT FROM pg_roles WHERE rolname='authenticated') THEN REVOKE ALL ON movie_assembly_jobs FROM authenticated; END IF;
END $$;

CREATE TABLE IF NOT EXISTS movie_assembly_checkpoints (
 movie_id uuid NOT NULL REFERENCES movie_assembly_jobs(movie_id) ON DELETE RESTRICT,
 owner_id uuid NOT NULL,
 source_fingerprint text NOT NULL CHECK (source_fingerprint ~ '^[a-f0-9]{64}$'),
 chapter_index integer NOT NULL CHECK(chapter_index BETWEEN 0 AND 11),
 manifest jsonb NOT NULL,
 committed_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(movie_id,chapter_index)
);
ALTER TABLE movie_assembly_checkpoints ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON movie_assembly_checkpoints FROM PUBLIC;
DO $$ BEGIN
IF EXISTS (SELECT FROM pg_roles WHERE rolname='anon') THEN REVOKE ALL ON movie_assembly_checkpoints FROM anon; END IF;
IF EXISTS (SELECT FROM pg_roles WHERE rolname='authenticated') THEN REVOKE ALL ON movie_assembly_checkpoints FROM authenticated; END IF;
END $$;
