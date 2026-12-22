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
            '(^|\D)(\d{3}\)[-. ]{0,2}|\d{3}[-. ]{1,2})\d{3}[-. ]\d{4}(\D|$)|\w@[\w-]+\.[A-Za-z]{2}'
        )
        or len(
            list_filter(
                regexp_extract_all(
                    upper(cdescr), '([A-Z0-9]{11})[ -]?[A-Z0-9]{2}[0-9]{4}(?:[^0-9]|$)', 1
                )
                || regexp_extract_all(upper(cdescr), '\bVIN\W{0,4}([A-Z0-9]{17,})', 1),
                lambda number: regexp_matches(number, '[0-9]')
            )
        ) > 0 as integer
    ) as is_contact_kept
from landed
