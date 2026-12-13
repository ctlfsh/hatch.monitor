-- Daily visits (sessions) per host from GSA's Digital Analytics Program, for the public site.
-- dap_days has a row only once a day's figures are complete; total leaves out DAP's "(other)" bucket.
CREATE TABLE IF NOT EXISTS dap_days (
    visit_date DATE PRIMARY KEY,
    total      BIGINT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS dap_visits (
    visit_date DATE NOT NULL REFERENCES dap_days(visit_date) ON DELETE CASCADE,
    host       TEXT NOT NULL,
    visits     BIGINT NOT NULL,
    PRIMARY KEY (visit_date, host)
);
