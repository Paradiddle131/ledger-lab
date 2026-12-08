-- One row per entity and fiscal period, labelled by the calendar year its first month starts in.
with months as (
    {{ fiscal_spine('month') }}
),

periods as (
    select
        starts.entity_id,
        extract(year from months.date_month)
        - case when extract(month from months.date_month) < starts.first_month then 1 else 0 end
            as fiscal_year,
        case
            when extract(month from months.date_month) >= starts.first_month
                then extract(month from months.date_month) - starts.first_month + 1
            else extract(month from months.date_month) - starts.first_month + 13
        end as fiscal_period,
        cast(months.date_month as date) as period_start,
        {{ dbt.last_day('months.date_month', 'month') }} as period_end
    from {{ ref('fiscal_year_starts') }} as starts
    cross join months
)

select
    periods.entity_id,
    periods.fiscal_year,
    periods.fiscal_period,
    periods.period_start,
    periods.period_end,
    period_status.status
from periods
left join {{ ref('period_status') }} as period_status
    on
        periods.entity_id = period_status.entity_id
        and periods.fiscal_year = period_status.fiscal_year
        and periods.fiscal_period = period_status.fiscal_period
where periods.fiscal_year between {{ var('fiscal_years').first }} and {{ var('fiscal_years').last }}
