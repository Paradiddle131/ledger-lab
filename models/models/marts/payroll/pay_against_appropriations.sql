-- Each ordinance line of a payroll account twice, as appropriated and as paid, with the people
-- paid from it on both rows: one amount column, so an aggregate of it sums one figure.
with paid as (
    select
        entity_id,
        fiscal_year,
        fund_code,
        department_code,
        appropriation_code,
        cast(sum(amount) as {{ dbt.type_numeric() }}) as paid,
        cast(count(distinct employee_key) as {{ dbt.type_int() }}) as employees
    from {{ ref('payroll') }}
    group by entity_id, fiscal_year, fund_code, department_code, appropriation_code
),

appropriated as (
    select
        entity_id,
        fiscal_year,
        fund_code,
        department_code,
        appropriation_code,
        cast(sum(appropriated) as {{ dbt.type_numeric() }}) as appropriated
    from {{ ref('appropriations') }}
    where appropriation_code in (select appropriation_code from paid)
    group by entity_id, fiscal_year, fund_code, department_code, appropriation_code
),

lines as (
    select
        entity_id,
        fiscal_year,
        fund_code,
        department_code,
        appropriation_code,
        coalesce(appropriated.appropriated, 0) as appropriated,
        coalesce(paid.paid, 0) as paid,
        coalesce(paid.employees, 0) as employees
    from appropriated
    full outer join paid
        using (entity_id, fiscal_year, fund_code, department_code, appropriation_code)
),

dated as (
    -- Chicago's fiscal year is the calendar year.
    select
        *,
        cast(concat(cast(fiscal_year as {{ dbt.type_string() }}), '-01-01') as date) as year_start
    from lines
)

{%- set line = [
    "cast(fiscal_year as " ~ dbt.type_string() ~ ")", "'|'", "fund_code", "'|'",
    "department_code", "'|'", "appropriation_code", "'|'",
] %}

select
    {{ dbt.hash(dbt.concat(line + ["'appropriated'"])) }} as pay_line_key,
    entity_id, 'USD' as currency, fiscal_year, year_start, fund_code, department_code,
    appropriation_code, 'appropriated' as measure, appropriated as amount, employees
from dated
union all
select
    {{ dbt.hash(dbt.concat(line + ["'paid'"])) }} as pay_line_key,
    entity_id, 'USD' as currency, fiscal_year, year_start, fund_code, department_code,
    appropriation_code, 'paid' as measure, paid as amount, employees
from dated
