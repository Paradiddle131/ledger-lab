-- One employee's pay element in one pay period. The served `<code> - <name>` codes lose their
-- letter prefix (`F0100` to `0100`) to match the Budget Ordinance's; `copy_number` keys repeats.
{%- set parts = ['fund', 'department', 'appropriation', 'title'] %}
with served as (
    select
        *,
        {{ dbt.hash(dbt.concat([
            "payroll_year", "'|'", "payroll_period", "'|'", "fund", "'|'", "department",
            "'|'", "appropriation", "'|'", "title", "'|'", "pay_element",
            "'|'", "employee_dataset_id", "'|'", "amount",
        ])) }} as row_hash
    from {{ landed_or_sample('landing', 'payroll-chicago', 'chicago_payroll_sample') }}
),

numbered as (
    select
        *,
        row_number() over (partition by row_hash) as copy_number
    from served
)

select
    {{ dbt.hash(dbt.concat(["row_hash", "'|'", "cast(copy_number as " ~ dbt.type_string() ~ ")"])) }}
        as payroll_key,
    'chicago' as entity_id,
    cast(payroll_year as {{ dbt.type_int() }}) as fiscal_year,
    cast(payroll_period as {{ dbt.type_int() }}) as payroll_period,
    employee_dataset_id as employee_key,
    {%- for part in parts %}
    substr({{ dbt.split_part(part, "' - '", 1) }}, 2) as {{ part }}_code,
    substr({{ part }}, {{ dbt.position("' - '", part) }} + 3) as {{ part }}_name,
    {%- endfor %}
    pay_element,
    cast(amount as decimal(18, 2)) as amount,
    copy_number
from numbered
