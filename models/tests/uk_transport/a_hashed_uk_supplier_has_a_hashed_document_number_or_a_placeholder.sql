-- A hashed supplier's transaction number must be hashed or a placeholder, or it finds them again.
select payment_key
from {{ ref('int_uk_transport__payments') }}
where
    vendor_is_hashed
    and document_number not like 'id:%'
    and document_number not in ('#', 'DIRECT DEBIT')
