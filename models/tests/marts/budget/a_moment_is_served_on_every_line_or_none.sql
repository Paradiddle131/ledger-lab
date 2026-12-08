-- Fails when a moment's null or figure state disagrees with the served rows: null on every line
-- of a year the file does not serve it, a figure on every line otherwise.
{%- set moments = {
    'StandOWB': 'draft_budget_eur',
    'StandO1': 'first_supplementary_eur',
    'StandSBS': 'september_supplementary_eur',
    'StandO2': 'second_supplementary_eur',
    'Realisatie': 'outturn_eur',
} %}

with lines as (
    {%- for moment, column in moments.items() %}
        select
            fiscal_year,
            '{{ moment }}' as moment,
            count(*) as lines,
            count({{ column }}) as figures
        from {{ ref('budget_against_outturn') }}
        group by fiscal_year
        {%- if not loop.last %}
            union all
        {%- endif %}
    {%- endfor %}
),

served as (
    select
        fiscal_year,
        moment,
        max(case when amount_eur <> 0 then 1 else 0 end) as has_non_zero
    from {{ ref('stg_nl_government__budget_moments') }}
    group by fiscal_year, moment
)

select
    lines.fiscal_year,
    lines.moment,
    lines.lines,
    lines.figures,
    served.has_non_zero
from lines
inner join served on lines.fiscal_year = served.fiscal_year and lines.moment = served.moment
where
    (lines.figures <> 0 and lines.figures <> lines.lines)
    or (served.has_non_zero = 1 and lines.figures = 0)
    or (served.has_non_zero = 0 and lines.figures <> 0)
