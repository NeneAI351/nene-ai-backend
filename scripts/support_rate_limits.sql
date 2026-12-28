-- Dedicated feedback/admin counters, no changes to existing Redis-backed routes.
CREATE TABLE IF NOT EXISTS public.support_rate_limits (
 bucket TEXT NOT NULL CHECK(bucket IN ('feedback-submit','feedback-own-screenshot','support-admin-access','support-admin-list','support-admin-detail','support-admin-screenshot','support-admin-status','payment-checkout','payment-verify')),
 scope_key TEXT NOT NULL CHECK(scope_key ~ '^(account:[0-9a-f]{64}|network:[0-9a-f]{32})$'),
 hits INTEGER NOT NULL CHECK(hits BETWEEN 1 AND 1001),
 expires_at TIMESTAMPTZ NOT NULL,
 PRIMARY KEY(bucket,scope_key)
);
CREATE INDEX IF NOT EXISTS idx_support_rate_limits_expiry ON public.support_rate_limits(expires_at);
ALTER TABLE public.support_rate_limits ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.support_rate_limits FROM PUBLIC,anon,authenticated;
GRANT SELECT,INSERT,UPDATE,DELETE ON public.support_rate_limits TO nene_api;
CREATE POLICY support_rate_limit_backend_only ON public.support_rate_limits FOR ALL TO nene_api USING (true) WITH CHECK (true);
