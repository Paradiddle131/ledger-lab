-- One row per posted ERP journal line that came from a source row (`ingest/erp/extract.py`).
select
    entity_id,
    journal_entry,
    cast(journal_line as bigint) as journal_line,
    cast(posting_date as date) as posting_date,
    account,
    cast(debit as {{ dbt.type_numeric() }}) as debit,
    cast(credit as {{ dbt.type_numeric() }}) as credit,
    currency,
    source_document_id
from {{ landed_or_sample('landing', 'erp-journal-lines', 'erp_journal_lines_sample') }}
