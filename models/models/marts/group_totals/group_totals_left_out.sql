-- Figures the group totals leave out, per entity, year, basis and rule: count, amount and payees.
-- A null year means the calendars do not cover it.
select
    entity_id,
    fiscal_year,
    basis,
    left_out_by,
    count(*) as figures,
    count(distinct coalesce(payee, figure_key)) as payees,
    currency,
    sum(amount) as amount
from {{ ref('int_group_totals__figures') }}
where left_out_by is not null
group by entity_id, fiscal_year, basis, left_out_by, currency
