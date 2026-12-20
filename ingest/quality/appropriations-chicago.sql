-- Derived columns the quality rules read from the landed appropriations.
select
    *,
    try_cast(_ordinance_amount_ as bigint) as dollars,
    cast(try_cast(_ordinance_amount_ as bigint) < 0 as integer) as is_negative
from landed
