{# Set on 2025, where 20 of 88 file-weeks raise an alarm. #}
{% set limit = 9 %}
with compared as (
    select
        *,
        avg(amount) over before as usual,
        stddev_samp(amount) over before as spread,
        count(amount) over before as weeks_before
    from {{ ref('feed_measures') }}
    window before as (
        partition by file, field, measure, watched
        order by week_no range between 12 preceding and 1 preceding
    )
),

scored as (
    -- A share that never moved has no spread; a move under a thousandth is no news.
    select *, abs(amount - usual) / greatest(spread, 0.001) as score
    from compared
    where weeks_before >= 8
)

select file, week_start, field, measure, watched, usual, amount, score
from scored
where score > {{ limit }}
