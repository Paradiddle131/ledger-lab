select *
from {{ ref('listed_company_revenue_tieout') }}
where regulator_value is distinct from platform_value and break_class is null
