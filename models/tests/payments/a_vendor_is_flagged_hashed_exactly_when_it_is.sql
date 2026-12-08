select payment_key, entity_id, vendor_is_hashed
from {{ ref('payments') }}
where vendor_is_hashed <> (vendor_name like 'person:%')
