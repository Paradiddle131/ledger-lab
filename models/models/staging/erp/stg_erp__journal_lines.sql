-- One row per posted ERP journal line that came from a source row (`ingest/erp/extract.py`).
select
    entity_id,
    journal_entry,
    journal_line,
    posting_date,
    account,
    debit,
    credit,
    currency,
    source_document_id
from {{ landed_or_sample('landing', 'erp-journal-lines', 'erp_journal_lines_sample') }}
