-- One row per annual revenue fact per filing, as the filings set lands it. The set writes a
-- 52- or 53-week year's end as the nearest month end.
select
    cik,
    concept,
    accession_number,
    form,
    cast(is_amendment as boolean) as is_amendment,
    cast(strptime(cast(filing_date as varchar), '%Y%m%d') as date) as filing_date,
    cast(strptime(cast(period_end as varchar), '%Y%m%d') as date) as period_end,
    unit,
    cast(value as decimal(20, 2)) as value
from {{ landed_or_sample('landing', 'sec-annual-filings', 'sec_annual_filings_sample') }}
where quarters = '4'
