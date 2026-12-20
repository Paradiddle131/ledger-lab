-- Chicago's appropriations: one row per Budget Ordinance line, in the payroll's codes.
select
    {{ dbt.hash(dbt.concat([
        "cast(fiscal_year as " ~ dbt.type_string() ~ ")", "'|'", "fund_code", "'|'",
        "department_code", "'|'", "appropriation_authority_code", "'|'", "appropriation_code",
    ])) }} as appropriation_key,
    entity_id,
    'USD' as currency,
    fiscal_year,
    fund_type,
    fund_code,
    fund_name,
    department_code,
    department_name,
    appropriation_authority_code,
    appropriation_authority_name,
    appropriation_code,
    appropriation_name,
    appropriated
from {{ ref('stg_chicago__appropriations') }}
