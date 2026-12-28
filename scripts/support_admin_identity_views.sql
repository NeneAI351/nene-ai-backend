-- Production least-privilege migration; apply only through the authorized DB admin.
-- Do not grant the API role access to auth tables or to MFA factor activation.
CREATE SCHEMA IF NOT EXISTS nene_feedback_private;
REVOKE ALL ON SCHEMA nene_feedback_private FROM PUBLIC,anon,authenticated;
CREATE OR REPLACE VIEW nene_feedback_private.owner_sessions WITH (security_barrier=true,security_invoker=false) AS
 SELECT s.id AS session_id,s.user_id,s.factor_id::text AS factor_id,s.aal::text AS aal
 FROM auth.sessions s JOIN auth.users a ON a.id=s.user_id
 WHERE s.user_id='99744e93-6ef2-44a5-8e87-8f9f1f9ab532'::uuid
 AND (s.not_after IS NULL OR s.not_after>NOW())
 AND a.email_confirmed_at IS NOT NULL AND a.deleted_at IS NULL
 AND NOT a.is_anonymous AND (a.banned_until IS NULL OR a.banned_until<=NOW());
CREATE OR REPLACE VIEW nene_feedback_private.owner_verified_factors WITH (security_barrier=true,security_invoker=false) AS
 SELECT id AS factor_id,user_id FROM auth.mfa_factors
 WHERE user_id='99744e93-6ef2-44a5-8e87-8f9f1f9ab532'::uuid AND factor_type='totp' AND status='verified';
REVOKE ALL ON nene_feedback_private.owner_sessions,nene_feedback_private.owner_verified_factors FROM PUBLIC,anon,authenticated;
GRANT USAGE ON SCHEMA nene_feedback_private TO nene_api;
GRANT SELECT ON nene_feedback_private.owner_sessions,nene_feedback_private.owner_verified_factors TO nene_api;
GRANT SELECT ON public.support_admin_factors TO nene_api;
GRANT INSERT ON public.support_admin_audit TO nene_api;
CREATE POLICY support_admin_factor_backend_read ON public.support_admin_factors FOR SELECT TO nene_api USING(user_id='99744e93-6ef2-44a5-8e87-8f9f1f9ab532'::uuid);
CREATE POLICY support_admin_audit_backend_insert ON public.support_admin_audit FOR INSERT TO nene_api WITH CHECK(admin_id='99744e93-6ef2-44a5-8e87-8f9f1f9ab532'::uuid);
