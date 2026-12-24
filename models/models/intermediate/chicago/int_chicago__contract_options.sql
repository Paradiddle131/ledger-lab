-- One row per extended contract in the reader's scope (`ingest/chicago/options.py`), with the last
-- day its own options and bridge reach, counted from the end date its original award serves.
with ends as (
    select
        contract_number,
        max(case when revision_number = '0' then ends_on end) as first_ends_on,
        max(ends_on) as last_ends_on
    from {{ ref('stg_chicago__contracts') }}
    group by contract_number
),

dated as (
    select
        options.*,
        ends.last_ends_on,
        cast(
            {{ dbt.dateadd('day', 'options.bridge_days', dbt.dateadd('month', 'options.option_months', 'ends.first_ends_on')) }}
            as date
        ) as options_end_on
    from {{ landed_or_sample('landing', 'contract-options', 'contract_options_sample') }} as options
    left join ends on options.contract_number = ends.contract_number
)

select
    contract_number,
    last_ends_on,
    options_end_on,
    until_new_award,
    until_orders_finish,
    page,
    case
        when pdf_sha256 is null then 'not_read'
        when contradicts_itself or options_end_on is null then 'terms_unclear'
        -- The City serves some ends a day or so off a whole number of months.
        when last_ends_on <= {{ dbt.dateadd('day', 3, 'options_end_on') }} then 'within_options'
        when until_new_award or until_orders_finish then 'past_options_with_open_wording'
        else 'past_options'
    end as extension_outcome
from dated
