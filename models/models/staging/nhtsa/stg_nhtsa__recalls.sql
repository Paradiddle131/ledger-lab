-- The served rows about vehicles: one per recall, vehicle and component.
select
    served.campno as recall_id,
    {{ compact_date('served.rcdate') }} as received_on,
    served.mfgname as manufacturer,
    {{ vehicle_names('served.maketxt', 'served.modeltxt') }},
    cast(nullif(served.yeartxt, '9999') as {{ dbt.type_bigint() }}) as model_year,
    {{ part_group('served.compname') }} as part_group,
    cast(served.potaff as {{ dbt.type_bigint() }}) as units_affected,
    served.do_not_drive = 'Yes' as do_not_drive,
    served.desc_defect as defect,
    served.conequence_defect as consequence,
    served.corrective_action as remedy
from {{ landed_or_sample('landing', 'nhtsa-recalls', 'nhtsa_recalls_sample') }} as served
left join {{ ref('nhtsa_part_groups') }} as renamed
    on trim({{ dbt.split_part('served.compname', "':'", 1) }}) = renamed.component
where served.rcltypecd = 'V'
