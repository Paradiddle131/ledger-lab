-- The ledger data product: one row per ERP journal line, in the universal journal's shape.
select
    lines.entity_id,
    calendar.fiscal_year,
    calendar.fiscal_period,
    lines.posting_date,
    lines.journal_entry,
    lines.journal_line,
    lines.account,
    lines.debit,
    lines.credit,
    lines.currency,
    lines.source_document_id not like 'accrual %' as derived,
    lines.source_document_id
from {{ ref('stg_erp__journal_lines') }} as lines
inner join {{ ref('fiscal_calendar') }} as calendar
    on lines.entity_id = calendar.entity_id and lines.posting_date = calendar.calendar_date
