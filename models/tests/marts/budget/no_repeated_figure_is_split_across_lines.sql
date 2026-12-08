-- Fails on each pair of lines sharing a non-zero figure at the same moment: the file repeats a
-- figure across two lines of one article. `known` lists the publisher's own errors.
{%- set figures = [
    'draft_budget_eur',
    'first_supplementary_eur',
    'september_supplementary_eur',
    'second_supplementary_eur',
    'outturn_eur',
] %}
{%- set known = [
    'nl-government-2026-O-IIB-1-1',
    'nl-government-2026-U-IIB-1-1',
] %}

select
    earlier.budget_line_key,
    later.budget_line_key as later_line_key
from {{ ref('budget_against_outturn') }} as earlier
inner join {{ ref('budget_against_outturn') }} as later
    on
        earlier.fiscal_year = later.fiscal_year
        and earlier.kind = later.kind
        and earlier.chapter_code = later.chapter_code
        and earlier.article_number = later.article_number
        and earlier.line_in_article < later.line_in_article
where
    (
        {%- for figure in figures %}
            (earlier.{{ figure }} <> 0 and earlier.{{ figure }} = later.{{ figure }})
            {%- if not loop.last %} or {% endif %}
        {%- endfor %}
    )
    and earlier.budget_line_key not in ('{{ known | join("', '") }}')
