-- Sums of the counted figures per entity, span and basis, in the entity's currency and the
-- reporting currency. `payees` counts distinct payees, so access rules can set a minimum group.
select
    {{ dbt.concat([
        'entity_id', "'-'",
        dbt.cast('fiscal_year', dbt.type_string()), "'-'",
        "coalesce(" ~ dbt.cast('fiscal_period', dbt.type_string()) ~ ", 'year')", "'-'",
        'basis',
    ]) }} as group_total_key,
    entity_id,
    fiscal_year,
    fiscal_period,
    period_start,
    period_end,
    basis,
    count(*) as figures,
    count(distinct coalesce(payee, figure_key)) as payees,
    currency,
    sum(amount) as amount,
    reporting_currency,
    sum(amount_at_actual_rates) as amount_at_actual_rates,
    sum(amount_at_constant_rates) as amount_at_constant_rates,
    constant_rates_on
from {{ ref('int_group_totals__figures') }}
where left_out_by is null
group by
    entity_id,
    fiscal_year,
    fiscal_period,
    period_start,
    period_end,
    basis,
    currency,
    reporting_currency,
    constant_rates_on
