-- One row per landed UK spend row, typed. A date or amount that does not cast becomes null,
-- never a dropped row, so the not-null tests catch it.
select
    source_file,
    source_row,
    {{ dbt.safe_cast(
        "substr(" ~ adapter.quote('date') ~ ", 7, 4) || '-' || substr(" ~ adapter.quote('date')
        ~ ", 4, 2) || '-' || substr(" ~ adapter.quote('date') ~ ", 1, 2)",
        "date",
    ) }} as payment_date,
    {{ dbt.safe_cast('amount', dbt.type_numeric()) }} as amount,
    supplier,
    transaction_number
from {{ landed_or_sample('landing', 'uk-transport-spend-2025', 'uk_transport_spend_sample') }}
