-- One row per listed company, concept and calendar year: the regulator's own figure, with the
-- period's end moved to the nearest month end, as the filings set writes it.
select
    cik,
    concept,
    cast(period_end as date) as period_end_served,
    cast(
        last_day(cast(period_end as date) - interval 15 day) as date
    ) as period_end,
    cast(value as decimal(20, 2)) as value,
    accession_number
from {{ landed_or_sample('landing', 'sec-revenue-frames', 'sec_revenue_frames_sample') }}
