-- One row per listed company, revenue concept and annual period the filings set reports: the
-- figure first filed, the latest the set holds, and the regulator's own figure beside them.
with filed as (
    select
        *,
        row_number() over (
            partition by cik, concept, unit, period_end order by filing_date, accession_number
        ) as first_filed,
        row_number() over (
            partition by cik, concept, unit, period_end
            order by filing_date desc, accession_number desc
        ) as last_filed
    from {{ ref('stg_sec__filed_revenue') }}
),

periods as (
    select
        original.cik,
        original.concept,
        original.unit,
        original.period_end,
        original.value as original_value,
        latest.value as platform_value,
        latest.accession_number as platform_accession_number,
        latest.is_amendment as platform_is_amendment
    from filed as original
    inner join filed as latest
        on
            original.cik = latest.cik
            and original.concept = latest.concept
            and original.unit = latest.unit
            and original.period_end = latest.period_end
    where original.first_filed = 1 and latest.last_filed = 1
)

select
    periods.*,
    frames.value as regulator_value,
    frames.accession_number as regulator_accession_number,
    frames.value - periods.platform_value as difference,
    periods.original_value <> periods.platform_value as is_restated,
    case
        when frames.value = periods.platform_value then null
        when periods.unit <> 'USD' then 'unit_mismatch'
        when frames.value is null then 'no_regulator_figure'
        when frames.accession_number not in (
            select accession_number from {{ ref('stg_sec__filed_revenue') }}
        ) then 'filed_outside_the_set'
    end as break_class
from periods
left join {{ ref('stg_sec__revenue_frames') }} as frames
    on
        periods.cik = frames.cik
        and periods.concept = frames.concept
        and periods.unit = 'USD'
        and periods.period_end = frames.period_end
