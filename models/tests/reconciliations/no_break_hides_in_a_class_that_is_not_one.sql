select contract_number, break_class, award_held_to, paid, difference
from {{ ref('chicago_contract_reconciliation') }}
where
    (not is_break and break_class <> 'no_fixed_award' and difference > rounding_allowance)
    or (break_class = 'paid_in_full' and abs(difference) > rounding_allowance)
    or (break_class = 'unspent' and difference >= -rounding_allowance)
    or (break_class = 'unpaid' and payment_rows > 0)
    or (break_class = 'no_fixed_award' and award_held_to <> 0)
    or (not in_contracts_table and break_class <> 'contract_not_found')
