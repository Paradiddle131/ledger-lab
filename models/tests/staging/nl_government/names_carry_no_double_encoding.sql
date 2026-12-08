select
    source_row,
    chapter_name,
    article_name
from {{ ref('stg_nl_government__budget_moments') }}
where
    chapter_name like '%Ã%'
    or article_name like '%Ã%'
    or chapter_name like '%Â%'
    or article_name like '%Â%'
    or chapter_name <> trim(chapter_name)
    or article_name <> trim(article_name)
