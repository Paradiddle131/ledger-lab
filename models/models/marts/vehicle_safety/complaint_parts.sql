-- One row per complaint and part group it names.
select distinct
    {{ dbt.concat(['complaint_id', "'|'", 'part_group']) }} as complaint_part_key,
    complaint_id,
    received_on,
    part_group
from {{ ref('stg_nhtsa__complaints') }}
