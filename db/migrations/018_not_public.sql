-- Why a site has nothing for the public to read. Its refusals (HTTP 401/403/429) count as "not public"
-- instead of "blocked", which is left for real sites that refuse the scraper. It is still checked weekly,
-- and the coordinator clears this as soon as a page loads.
ALTER TABLE urls ADD COLUMN IF NOT EXISTS not_public TEXT;

-- Each of these has refused every visit for weeks. Looked at by hand on 2026-12-31.
UPDATE urls u SET not_public = s.reason, updated_at = now()
  FROM (VALUES
        ('https://visas.gov',       'staff login'),
        ('https://mytreasury.gov',  'refuses normal browsers too'),
        ('https://creators.gov',    'bare 403, no page'),
        ('https://symbols.gov',     'web app switched off'),
        ('https://goodjobs.gov',    'leads to a page that was removed'),
        ('https://nextlegends.gov', 'leads to an unpublished page')
       ) AS s(url, reason)
 WHERE u.url = s.url AND u.not_public IS NULL
   AND NOT EXISTS (SELECT 1 FROM scrape_observations o
                    WHERE o.url_id = u.id AND o.observed_at > now() - interval '14 days');
