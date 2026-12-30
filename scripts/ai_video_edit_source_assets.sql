BEGIN;
ALTER TABLE public.media_assets ADD COLUMN IF NOT EXISTS duration_seconds NUMERIC(8,4);
ALTER TABLE public.media_assets DROP CONSTRAINT IF EXISTS media_assets_asset_type_check;
ALTER TABLE public.media_assets ADD CONSTRAINT media_assets_asset_type_check CHECK (asset_type IN ('source_image','source_video'));
ALTER TABLE public.media_assets ADD CONSTRAINT media_assets_source_video_constraints CHECK (
 asset_type <> 'source_video' OR (content_type='video/mp4' AND duration_seconds IS NOT NULL AND duration_seconds BETWEEN 1 AND 10)
);
COMMIT;
