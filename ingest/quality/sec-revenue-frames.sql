-- Quality flags over the landed revenue frames: each row as landed, plus the typed values the
-- suite reads.
select
    *,
    try_cast(value as hugeint) as value_number,
    cast(
        try_strptime(period_start, '%Y-%m-%d') is null or try_strptime(period_end, '%Y-%m-%d') is null
        as integer
    ) as is_impossible_period_day,
    date_diff('day', try_strptime(period_start, '%Y-%m-%d'), try_strptime(period_end, '%Y-%m-%d'))
        as period_days,
    case
        when strftime(try_strptime(period_end, '%Y-%m-%d'), '%m-%d') <> '12-31'
            then concat_ws(' ', cik, concept, calendar_year)
    end as off_calendar_period
from landed
