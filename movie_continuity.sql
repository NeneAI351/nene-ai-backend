-- Private continuity gate; no migration against production until approved.
CREATE TABLE IF NOT EXISTS movie_scene_references(
 movie_id uuid NOT NULL,owner_id uuid NOT NULL,scene_index integer NOT NULL CHECK(scene_index BETWEEN 1 AND 119),
 predecessor_id uuid NOT NULL,asset_id uuid NOT NULL UNIQUE,
 state text NOT NULL DEFAULT 'queued' CHECK(state IN('queued','running','ready','failed')),
 token uuid,lease_until timestamptz,attempts int NOT NULL DEFAULT 0 CHECK(attempts BETWEEN 0 AND 3),
 source_sha256 text,frame_sha256 text,created_at timestamptz NOT NULL DEFAULT now(),updated_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(movie_id,scene_index),
 FOREIGN KEY(movie_id,owner_id) REFERENCES movie_studio_movies(id,user_id) ON DELETE CASCADE,
 CHECK ((state='running')=(token IS NOT NULL AND lease_until IS NOT NULL)),
 CHECK (state<>'ready' OR (source_sha256 ~ '^[a-f0-9]{64}$' AND frame_sha256 ~ '^[a-f0-9]{64}$'))
);
ALTER TABLE movie_scene_references ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON movie_scene_references FROM PUBLIC;
DO $$ BEGIN
 IF EXISTS(SELECT FROM pg_roles WHERE rolname='anon') THEN REVOKE ALL ON movie_scene_references FROM anon; END IF;
 IF EXISTS(SELECT FROM pg_roles WHERE rolname='authenticated') THEN REVOKE ALL ON movie_scene_references FROM authenticated; END IF;
END $$;
