-- Private staging migration; not applied to production.
CREATE TABLE IF NOT EXISTS movie_assembly_dispatch (
 movie_id UUID NOT NULL REFERENCES movie_assembly_jobs(movie_id) ON DELETE CASCADE,
 owner_id UUID NOT NULL, source_fingerprint TEXT NOT NULL,
 attempt INT NOT NULL CHECK(attempt BETWEEN 1 AND 3),
 request_id UUID NOT NULL UNIQUE, remote_run_id TEXT UNIQUE,
 state TEXT NOT NULL CHECK(state IN ('starting','accepted','unknown','terminal')),
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
 CHECK ((state IN ('accepted','terminal')) = (remote_run_id IS NOT NULL)),
 PRIMARY KEY(movie_id,attempt)
);
ALTER TABLE movie_assembly_dispatch ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON movie_assembly_dispatch FROM PUBLIC;
DO $$ BEGIN
 IF EXISTS(SELECT FROM pg_roles WHERE rolname='anon') THEN REVOKE ALL ON movie_assembly_dispatch FROM anon; END IF;
 IF EXISTS(SELECT FROM pg_roles WHERE rolname='authenticated') THEN REVOKE ALL ON movie_assembly_dispatch FROM authenticated; END IF;
END $$;
