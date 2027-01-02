-- Private candidate only. Owner-reviewed SQL separate from existing generation schema.
CREATE TABLE IF NOT EXISTS movie_studio_movies(
 id UUID PRIMARY KEY, user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 plan_key TEXT NOT NULL, request_hash TEXT NOT NULL, title TEXT NOT NULL,
 minutes INT NOT NULL CHECK(minutes IN(5,10,15,30,60)), input JSONB NOT NULL,
 fingerprint TEXT NOT NULL, scene_cap NUMERIC(12,2) NOT NULL CHECK(scene_cap>0),
 total_credits NUMERIC(12,2) NOT NULL CHECK(total_credits>0),
 status TEXT NOT NULL CHECK(status IN ('draft','queued','generating','paused','cancelling','cancelled','failed','ready_for_assembly','assembling','completed')),
 confirm_key TEXT, reason TEXT, source_manifest JSONB NOT NULL DEFAULT '[]'::jsonb, output_manifest JSONB,
 completed_chapters INT NOT NULL DEFAULT 0, completed_scenes INT NOT NULL DEFAULT 0,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 UNIQUE(user_id,plan_key), UNIQUE(id,user_id)
);
CREATE TABLE IF NOT EXISTS movie_studio_chapters(
 movie_id UUID NOT NULL, user_id UUID NOT NULL, chapter_index INT NOT NULL,
 story_id UUID NOT NULL UNIQUE, scene_count INT NOT NULL CHECK(scene_count BETWEEN 1 AND 10),
 status TEXT NOT NULL CHECK(status IN ('planned','queued','completed','failed')),
 PRIMARY KEY(movie_id,chapter_index), FOREIGN KEY(movie_id,user_id) REFERENCES movie_studio_movies(id,user_id) ON DELETE CASCADE
);
ALTER TABLE movie_studio_movies ADD COLUMN IF NOT EXISTS output_manifest JSONB;
CREATE INDEX IF NOT EXISTS movie_studio_queue ON movie_studio_movies(updated_at) WHERE status IN ('queued','generating','cancelling');
ALTER TABLE movie_studio_movies ENABLE ROW LEVEL SECURITY;
ALTER TABLE movie_studio_chapters ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON movie_studio_movies,movie_studio_chapters FROM PUBLIC;
DO $$ BEGIN
 IF EXISTS (SELECT FROM pg_roles WHERE rolname='anon') THEN REVOKE ALL ON movie_studio_movies,movie_studio_chapters FROM anon; END IF;
 IF EXISTS (SELECT FROM pg_roles WHERE rolname='authenticated') THEN REVOKE ALL ON movie_studio_movies,movie_studio_chapters FROM authenticated; END IF;
END $$;
-- Before release, explicitly grant only needed privileges to dedicated runtime roles.
