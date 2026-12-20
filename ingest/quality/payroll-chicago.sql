-- Derived columns the quality rules read from the landed payroll.
select
    *,
    try_cast(payroll_period as integer) as period_number,
    cast(round(try_cast(amount as decimal(18, 2)) * 100) as bigint) as amount_cents,
    cast(try_cast(amount as decimal(18, 2)) < 0 as integer) as is_negative
from landed
