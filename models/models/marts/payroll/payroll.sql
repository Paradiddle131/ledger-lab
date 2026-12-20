-- The payroll data product: one row per employee, pay period and pay element as the City costs it.
select
    payroll_key,
    entity_id,
    'USD' as currency,
    fiscal_year,
    payroll_period,
    employee_key,
    department_code,
    department_name,
    fund_code,
    fund_name,
    appropriation_code,
    appropriation_name,
    title_code,
    title_name,
    pay_element,
    amount
from {{ ref('stg_chicago__payroll') }}
