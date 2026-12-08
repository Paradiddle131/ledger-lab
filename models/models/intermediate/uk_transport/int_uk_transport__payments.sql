-- DfT payments in the shared payments shape, from each month's latest file, on UK fiscal periods.
-- A left join keeps a date the calendar lacks, so its test fails instead.
select
    'uk-transport:' || versions.source_file || ':'
    || cast(versions.source_row as {{ dbt.type_string() }}) as payment_key,
    'uk-transport' as entity_id,
    'GBP' as currency,
    versions.payment_date,
    fiscal_calendar.fiscal_year,
    fiscal_calendar.fiscal_period,
    versions.amount,
    versions.supplier as vendor_name,
    versions.supplier like 'person:%' as vendor_is_hashed,
    versions.transaction_number as document_number,
    cast(null as {{ dbt.type_string() }}) as contract_number,
    cast(null as {{ dbt.type_numeric() }}) as award_after_revisions,
    'uk-transport-spend-2025' as source_table,
    false as is_repeat
from {{ ref('int_uk_transport__payment_versions') }} as versions
left join {{ ref('fiscal_calendar') }} as fiscal_calendar
    on
        fiscal_calendar.entity_id = 'uk-transport'
        and versions.payment_date = fiscal_calendar.calendar_date
where versions.is_current
