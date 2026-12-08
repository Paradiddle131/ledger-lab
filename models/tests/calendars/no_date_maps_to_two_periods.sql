select
    entity_id,
    calendar_date,
    count(*) as periods
from {{ ref('fiscal_calendar') }}
group by entity_id, calendar_date
having count(*) > 1
