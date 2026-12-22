-- The served rows about a vehicle: one per complaint and component. Rows of a complaint about its
-- tyre, child seat or other equipment are left out.
select
    served.odino as complaint_id,
    {{ compact_date('served.ldate') }} as received_on,
    -- 1969-12-31 stands for no date given.
    {{ compact_date("nullif(served.faildate, '19691231')") }} as incident_on,
    {{ vehicle_names('served.maketxt', 'served.modeltxt') }},
    cast(nullif(served.yeartxt, '9999') as {{ dbt.type_bigint() }}) as model_year,
    served.crash = 'Y' as crash,
    served.fire = 'Y' as fire,
    cast(served.injured as {{ dbt.type_bigint() }}) as injuries,
    cast(served.deaths as {{ dbt.type_bigint() }}) as deaths,
    {{ part_group('served.compdesc') }} as part_group,
    served.cdescr as narrative
from {{ landed_or_sample('landing', 'nhtsa-complaints', 'nhtsa_complaints_sample') }} as served
left join {{ ref('nhtsa_part_groups') }} as renamed
    on trim({{ dbt.split_part('served.compdesc', "':'", 1) }}) = renamed.component
where served.prod_type = 'V'
