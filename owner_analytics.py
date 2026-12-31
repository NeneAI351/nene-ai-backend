"""Owner analytics over retained operational records, no new telemetry.

The only caller is the existing authenticated, step-up-MFA support-admin router.
No identifiers, input prompts, account details or transaction references are returned.
Dates are Lagos/WAT calendar days. All calculations use one database snapshot.
"""
ANALYTICS_SQL = """
WITH bounds AS (
  SELECT (timezone('Africa/Lagos', now())::date - (%s::int - 1)) AS start_day,
         timezone('Africa/Lagos', now())::date AS today,
         now() AS end_at
), window_bounds AS (
  SELECT start_day, today, end_at,
    start_day::timestamp AT TIME ZONE 'Africa/Lagos' AS start_at
  FROM bounds
), calendar AS (
  SELECT gs::date AS day
  FROM window_bounds b CROSS JOIN LATERAL
  generate_series(b.start_day::timestamp,b.today::timestamp,'1 day'::interval) gs
), jobs AS (
  SELECT timezone('Africa/Lagos',g.created_at)::date AS day,g.user_id,g.status
  FROM generations g CROSS JOIN window_bounds b
  WHERE g.created_at>=b.start_at AND g.created_at<b.end_at
), plan_events AS (
  SELECT timezone('Africa/Lagos',p.created_at)::date AS day,p.user_id,p.status
  FROM director_plans p CROSS JOIN window_bounds b
  WHERE p.created_at>=b.start_at AND p.created_at<b.end_at
), direct_charges AS (
  SELECT timezone('Africa/Lagos',l.created_at)::date AS day,l.user_id,l.entry_type,-l.amount AS credits
  FROM credit_ledger l CROSS JOIN window_bounds b
  WHERE l.created_at>=b.start_at AND l.created_at<b.end_at AND l.amount<0
    AND (l.entry_type IN ('photo_design_charge','editor_export_charge','translation_charge')
      OR (l.entry_type='capture' AND left(l.operation_key,9)='director:'
          AND right(l.operation_key,8)=':capture'))
), generation_captures AS (
  SELECT timezone('Africa/Lagos',w.created_at)::date AS day,w.amount AS credits
  FROM wallet_operations w CROSS JOIN window_bounds b
  WHERE w.created_at>=b.start_at AND w.created_at<b.end_at AND w.operation_type='capture'
), creator_events AS (
  SELECT day,user_id FROM jobs WHERE user_id IS NOT NULL
  UNION ALL SELECT day,user_id FROM plan_events
  UNION ALL SELECT day,user_id FROM direct_charges
), credits_events AS (
  SELECT day,credits FROM direct_charges
  UNION ALL SELECT day,credits FROM generation_captures
), confirmed_payments AS (
  SELECT timezone('Africa/Lagos',p.paid_at)::date AS day,p.amount_kobo
  FROM payment_orders p CROSS JOIN window_bounds b
  WHERE p.paid_at>=b.start_at AND p.paid_at<b.end_at
    AND p.provider='paystack' AND p.mode='live' AND p.status='success'
    AND p.currency='NGN' AND p.provider_transaction_id IS NOT NULL
    AND EXISTS (SELECT 1 FROM credit_ledger l
      WHERE l.user_id=p.user_id AND l.operation_key='payment:'||p.reference
      AND l.entry_type='purchase' AND l.amount=p.credits
      AND l.metadata->>'provider'='paystack' AND l.metadata->>'reference'=p.reference)
), job_days AS (
  SELECT day,count(*) AS jobs,count(*) FILTER(WHERE status='succeeded') AS succeeded,
    count(*) FILTER(WHERE status='failed') AS failed,
    count(*) FILTER(WHERE status NOT IN ('succeeded','failed')) AS other
  FROM jobs GROUP BY day
), active_days AS (
  SELECT day,count(DISTINCT user_id) AS active FROM creator_events GROUP BY day
), credit_days AS (
  SELECT day,sum(credits) AS credits FROM credits_events GROUP BY day
), payment_days AS (
  SELECT day,count(*) AS receipts,sum(amount_kobo) AS kobo FROM confirmed_payments GROUP BY day
), daily AS (
  SELECT c.day,coalesce(j.jobs,0) AS jobs,
    coalesce(j.succeeded,0) AS succeeded,coalesce(j.failed,0) AS failed,
    coalesce(j.other,0) AS other,coalesce(a.active,0) AS active,
    coalesce(k.credits,0) AS credits,coalesce(p.receipts,0) AS receipts,coalesce(p.kobo,0) AS revenue_kobo
  FROM calendar c LEFT JOIN job_days j USING(day)
    LEFT JOIN active_days a USING(day) LEFT JOIN credit_days k USING(day)
    LEFT JOIN payment_days p USING(day)
)
SELECT jsonb_build_object(
    'timezone','Africa/Lagos',
    'start_day',(SELECT start_day FROM window_bounds),
    'through_day',(SELECT today FROM window_bounds),
    'as_of',(SELECT end_at FROM window_bounds),
    'current_app_accounts',(SELECT count(*) FROM users WHERE status='active'),
    'creation_active_accounts',(SELECT count(DISTINCT user_id) FROM creator_events),
    'generation_jobs',coalesce(sum(jobs),0),
    'succeeded_jobs',coalesce(sum(succeeded),0),
    'failed_jobs',coalesce(sum(failed),0),
    'other_jobs',coalesce(sum(other),0),
    'successful_director_plans',(SELECT count(*) FROM plan_events WHERE status='succeeded'),
    'charged_photo_edits',(SELECT count(*) FROM direct_charges WHERE entry_type='photo_design_charge'),
    'paid_editor_exports',(SELECT count(*) FROM direct_charges WHERE entry_type='editor_export_charge'),
    'charged_translations',(SELECT count(*) FROM direct_charges WHERE entry_type='translation_charge'),
    'credits_consumed',coalesce(sum(credits),0)::text,
    'paystack_receipts',coalesce(sum(receipts),0),
    'paystack_gross_kobo',coalesce(sum(revenue_kobo),0)::text,
    'daily',coalesce(jsonb_agg(jsonb_build_object(
        'day', day,'jobs',jobs,'succeeded',succeeded,'failed',failed,'other',other,
        'active',active,'credits',credits::text,'receipts',receipts,'revenue_kobo',revenue_kobo::text
      ) ORDER BY day),'[]'::jsonb)
) AS analytics
FROM daily
"""


async def read_owner_analytics(conn, days: int) -> dict:
    if type(days) is not int or days not in (7, 30):
        raise ValueError("Unsupported analytics period.")
    row = await (await conn.execute(ANALYTICS_SQL, (days,))).fetchone()
    if row is None or not isinstance(row.get("analytics"), dict):
        raise RuntimeError("Analytics snapshot unavailable.")
    return row["analytics"]
