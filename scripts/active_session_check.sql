-- Apply as one transaction before the corresponding production API release.
BEGIN;
CREATE SCHEMA IF NOT EXISTS nene_security_private;
REVOKE ALL ON SCHEMA nene_security_private FROM PUBLIC, anon, authenticated;
CREATE OR REPLACE FUNCTION nene_security_private.session_is_active(session_id uuid)
RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
AS $$
 SELECT EXISTS(
   SELECT 1 FROM auth.sessions AS s JOIN auth.users AS u ON u.id = s.user_id
   WHERE s.id = $1 AND s.user_id = auth.uid()
     AND (s.not_after IS NULL OR s.not_after > pg_catalog.now())
     AND u.email_confirmed_at IS NOT NULL AND u.deleted_at IS NULL
     AND NOT u.is_anonymous
     AND (u.banned_until IS NULL OR u.banned_until <= pg_catalog.now())
 );
$$;
REVOKE ALL ON FUNCTION nene_security_private.session_is_active(uuid) FROM PUBLIC, anon, authenticated;
GRANT USAGE ON SCHEMA nene_security_private TO nene_api;
GRANT EXECUTE ON FUNCTION nene_security_private.session_is_active(uuid) TO nene_api;
-- Expand only the bucket allowlist; retain all existing feedback counters.
ALTER TABLE public.support_rate_limits DROP CONSTRAINT support_rate_limits_bucket_check,
 ADD CONSTRAINT support_rate_limits_bucket_check
 CHECK(bucket IN ('feedback-submit','feedback-own-screenshot','support-admin-access','support-admin-list','support-admin-detail','support-admin-screenshot','support-admin-status','payment-checkout','payment-verify'));
COMMIT;
