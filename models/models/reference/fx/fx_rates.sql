-- One row per day and currency: a closed day carries the last published rate for up to four days.
-- Days beyond that have no row, so a translation finds no rate instead of a far-away one.
with published as (
    select
        published_on,
        currency,
        units_per_euro,
        coalesce(
            lead(published_on) over (partition by currency order by published_on),
            cast({{ dbt.dateadd('day', 1, 'published_on') }} as date)
        ) as next_published_on
    from {{ ref('fx_published_rates') }}
),

carried as (
    select 0 as days
    union all
    select 1
    union all
    select 2
    union all
    select 3
    union all
    select 4
),

spread as (
    select
        cast({{ dbt.dateadd('day', 'carried.days', 'published.published_on') }} as date) as rate_on,
        published.currency,
        published.units_per_euro,
        published.published_on,
        published.next_published_on
    from published
    cross join carried
)

select
    rate_on,
    currency,
    units_per_euro,
    published_on
from spread
where rate_on < next_published_on
