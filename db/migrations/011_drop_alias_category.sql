-- 'alias' is retired: distinct-page counting (010) handles every duplicate address, so doc.gov is
-- counted like the other extra addresses instead of being left out by hand.
UPDATE domains SET site_category = 'agency' WHERE site_category = 'alias';

ALTER TABLE domains DROP CONSTRAINT IF EXISTS domains_site_category_check;
ALTER TABLE domains ADD CONSTRAINT domains_site_category_check
    CHECK (site_category IN ('agency', 'archive', 'news'));
