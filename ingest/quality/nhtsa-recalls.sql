-- Derived columns the quality rules read from the landed recalls.
select
    *,
    case when try_strptime(rcdate, '%Y%m%d') is not null then cast(rcdate as integer) end as received_on,
    try_cast(nullif(yeartxt, '9999') as integer) as model_year,
    try_cast(potaff as bigint) as units,
    case when rcltypecd = 'V' then campno end as vehicle_recall,
    cast(yeartxt = '9999' as integer) as is_model_year_missing
from landed
