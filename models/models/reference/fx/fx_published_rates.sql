-- One row per ECB publication date and currency: units of the currency one euro buys, as a
-- decimal. The euro's own leg is 1 on every date. The `source_rows` var picks sample or landed rates.
{%- set rates = landed_or_sample('ecb', 'rates', 'ecb_rates_sample') %}

with served as (
    select
        cast({{ adapter.quote('date') }} as date) as published_on,
        currency,
        rate as published_rate,
        cast(rate as {{ dbt.type_numeric() }}) as units_per_euro
    from {{ rates }}
)

select
    published_on,
    currency,
    published_rate,
    units_per_euro
from served

union all

select distinct
    published_on,
    'EUR' as currency,
    '1' as published_rate,
    cast(1 as {{ dbt.type_numeric() }}) as units_per_euro
from served
