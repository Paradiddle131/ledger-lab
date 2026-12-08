-- One row per City contract row, typed: the original award or a revision, whose amount is the
-- change it makes (negative takes money off).
select
    purchase_order_contract_number as contract_number,
    revision_number,
    specification_number,
    contract_type,
    procurement_type,
    department,
    vendor_name,
    vendor_name like 'person:%' as vendor_is_hashed,
    cast(substr(approval_date, 1, 10) as date) as approved_on,
    cast(substr(start_date, 1, 10) as date) as starts_on,
    cast(substr(end_date, 1, 10) as date) as ends_on,
    cast(award_amount as {{ dbt.type_numeric() }}) as award_amount
from {{ landed_or_sample('landing', 'chicago-contracts', 'chicago_contracts_sample') }}
