-- Derived columns the quality rules read from the landed complaints.
select
    *,
    case when try_strptime(ldate, '%Y%m%d') is not null then cast(ldate as integer) end as received_on,
    try_cast(nullif(yeartxt, '9999') as integer) as model_year,
    try_cast(injured as integer) + try_cast(deaths as integer) as people_hurt,
    case when prod_type = 'V' then odino end as vehicle_complaint,
    cast(faildate = '19691231' as integer) as is_incident_day_missing,
    cast(
        regexp_matches(
            cdescr,
            '\b\d{3}\)?[-. ]{1,2}\d{3}[-. ]\d{4}\b|\w@[\w-]+\.[A-Za-z]{2}'
            || '|\b[A-HJ-NPR-Z0-9]{13}[0-9]{4}\b'
        ) as integer
    ) as is_contact_kept
from landed
