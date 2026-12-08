-- One row per day the fiscal calendars span, for MetricFlow's metric time.
select cast(date_day as date) as date_day
from ({{ fiscal_spine('day') }}) as days
