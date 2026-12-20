-- Payroll as masked readers see it; the tagged column follows access/columns.yaml.
select
    payroll_key,
    entity_id,
    currency,
    fiscal_year,
    payroll_period,
    {{ mask('employee_key', 'hash') }} as employee_key,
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
from {{ ref('payroll') }}
