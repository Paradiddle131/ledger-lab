-- What `ingest/chicago/options.py` read of each contract's original, null where it read none.
select
    contract_number,
    option_months,
    bridge_days,
    page,
    until_new_award,
    until_orders_finish,
    contradicts_itself,
    pdf_sha256
from {{ landed_or_sample('landing', 'contract-options', 'contract_options_sample') }}
