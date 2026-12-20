-- One row per line of Chicago's 2025 Budget Ordinance: a fund, department, appropriation
-- authority and account, and the dollars appropriated. The file carries no year column.
select
    'chicago' as entity_id,
    2025 as fiscal_year,
    fund_type,
    fund_code,
    fund_description as fund_name,
    lpad(department_number, 2, '0') as department_code,
    department_description as department_name,
    appropriation_authority as appropriation_authority_code,
    appropriation_authority_description as appropriation_authority_name,
    appropriation_account as appropriation_code,
    appropriation_account_description as appropriation_name,
    cast(_ordinance_amount_ as {{ dbt.type_numeric() }}) as appropriated
from {{ landed_or_sample('landing', 'appropriations-chicago', 'chicago_appropriations_sample') }}
