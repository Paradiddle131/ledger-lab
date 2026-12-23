{#- A landed file's weekly measures, one row per week, column, measure and watched value, up to the
    last week complete on `feed_day`, the day the landed files stand for or a replayed one. `coded` columns hold few enough values to count. -#}
{% macro feed_measures(file, sample_seed, record, day, coded, texts) %}
{%- set feed_day = var('feed_day', '2026-12-21') -%}
{%- set first = "cast('2025-01-06' as date)" -%}
{%- set last = "cast('" ~ feed_day ~ "' as date)" -%}
with weeks as (
    select
        cast(date_week as date) as week_start,
        cast({{ dbt.datediff(first, 'date_week', 'day') }} / 7 as {{ dbt.type_int() }}) as week_no
    from ({{ dbt.date_spine('week', first, last) }}) as spine
    where {{ dbt.datediff('date_week', last, 'day') }} >= 6
),

served as (
    select
        *,
        {{ compact_date(day) }} as received_on,
        cast(
            floor({{ dbt.datediff(first, compact_date(day), 'day') }} / 7) as {{ dbt.type_int() }}
        ) as week_no
    from {{ landed_or_sample('landing', file, sample_seed) }}
    where {{ day }} between '20250106' and '{{ feed_day | replace("-", "") }}'
),

weekly as (
    select
        week_no,
        count(*) as served_rows,
        count(distinct {{ record }}) as records,
        max(received_on) as last_day
        {%- for column in coded + texts %},
        avg(case when trim({{ column }}) = '' or {{ column }} is null then 1 else 0 end) as {{ column }}_blank,
        avg(length({{ column }})) as {{ column }}_length
        {%- endfor %}
    from served
    group by week_no
),

daily as (
    select week_no, received_on, count(*) as served_rows
    from served
    group by week_no, received_on
),

counted as (
    {%- for column in coded %}
    select week_no, '{{ column }}' as field, {{ column }} as watched, count(*) as served_rows
    from served
    group by week_no, {{ column }}
    {%- if not loop.last %} union all{% endif %}
    {%- endfor %}
),

seen as (
    select
        *,
        week_no - lag(week_no) over (partition by field, watched order by week_no) as weeks_since,
        sum(served_rows) over (partition by field, week_no) as week_rows
    from counted
),

-- What a value common in the weeks before is measured on.
common as (
    select weeks.week_no, before.field, before.watched
    from weeks
    inner join counted as before
        on before.week_no between weeks.week_no - 12 and weeks.week_no - 1
    inner join (
        select weeks.week_no, sum(weekly.served_rows) as served_rows
        from weeks
        inner join weekly on weekly.week_no between weeks.week_no - 12 and weeks.week_no - 1
        group by weeks.week_no
    ) as every on weeks.week_no = every.week_no
    group by weeks.week_no, before.field, before.watched
    having sum(before.served_rows) >= 0.02 * min(every.served_rows)
),

measured as (
    select weeks.week_no, '' as field, 'rows' as measure, '' as watched, coalesce(weekly.served_rows, 0) as amount
    from weeks left join weekly on weeks.week_no = weekly.week_no
    union all
    select weeks.week_no, '', 'days since the last row', '',
        {{ dbt.datediff('max(weekly.last_day) over (order by weeks.week_no)', 'weeks.week_start', 'day') }} + 6
    from weeks left join weekly on weeks.week_no = weekly.week_no
    union all
    select week_no, '', 'rows per record', '', served_rows / records from weekly
    union all
    select week_no, '', 'share received on one day', '', max(served_rows) / sum(served_rows) from daily group by week_no
    {%- for column in coded + texts %}
    union all
    select week_no, '{{ column }}', 'share left blank', '', {{ column }}_blank from weekly
    union all
    select week_no, '{{ column }}', 'average length', '', {{ column }}_length from weekly
    {%- endfor %}
    union all
    select week_no, field, 'share of values not seen in the 12 weeks before', '',
        sum(case when weeks_since <= 12 then 0 else served_rows end) / sum(served_rows)
    from seen group by week_no, field
    union all
    select common.week_no, common.field, 'share of one value', common.watched,
        coalesce(counted.served_rows, 0) / weekly.served_rows
    from common
    inner join weekly on common.week_no = weekly.week_no
    left join counted
        on common.week_no = counted.week_no and common.field = counted.field and common.watched = counted.watched
)

select '{{ file }}' as file, weeks.week_start, measured.*
from measured
inner join weeks on measured.week_no = weeks.week_no
{% endmacro %}
