-- Debits less credits per entity and period: any period that does not net to zero fails.
select entity_id, fiscal_year, fiscal_period, sum(debit) - sum(credit) as net
from {{ ref('ledger') }}
group by entity_id, fiscal_year, fiscal_period
having sum(debit) - sum(credit) <> 0
