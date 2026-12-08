-- One row per served Dutch budget row, typed. Amounts are as served, wrong or missing figures
-- included; the file's thousands become euros exactly, so no figure is rounded.
{%- set served = landed_or_sample('nl_government', 'budget', 'nl_government_budget_sample') %}

select
    cast(source_row as {{ dbt.type_int() }}) as source_row,
    cast(Begrotingsjaar as {{ dbt.type_int() }}) as fiscal_year,
    VUO as kind,
    HoofdstukRomeins as chapter_code,
    trim(replace(replace(Hoofdstuknaam, 'Ã§', 'ç'), 'Ã©', 'é')) as chapter_name,
    Artikelnummer as article_number,
    trim(replace(replace(Artikelnaam, 'Ã§', 'ç'), 'Ã©', 'é')) as article_name,
    moment,
    cast(cast(amount as {{ dbt.type_numeric() }}) * 1000 as {{ dbt.type_numeric() }}) as amount_eur,
    unit as served_unit
from {{ served }}
