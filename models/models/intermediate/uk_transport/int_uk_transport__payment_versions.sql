-- Each landed row with its file's month; only a month's latest file's rows are current.
with staged as (
    select
        staged.*,
        cast({{ dbt.date_trunc('month', 'staged.payment_date') }} as date) as file_month,
        files.published_at
    from {{ ref('stg_uk_transport__spend') }} as staged
    left join {{ ref('uk_transport_spend_files') }} as files
        on staged.source_file = files.source_file
)

select
    source_file,
    source_row,
    file_month,
    published_at,
    coalesce(published_at = max(published_at) over (partition by file_month), false) as is_current,
    payment_date,
    amount,
    supplier,
    transaction_number
from staged
