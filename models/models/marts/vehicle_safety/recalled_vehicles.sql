-- One row per recall, vehicle (make, model, model year) and part group it covers.
select distinct
    {{ dbt.concat(['served.recall_id', "'|'", 'served.make_key', "'|'", 'served.model_key', "'|'",
        "coalesce(cast(served.model_year as " ~ dbt.type_string() ~ "), '')", "'|'",
        'served.part_group']) }} as recalled_vehicle_key,
    served.recall_id,
    names.make,
    names.model,
    served.model_year,
    served.part_group
from {{ ref('stg_nhtsa__recalls') }} as served
inner join {{ ref('int_nhtsa__vehicle_names') }} as names
    on served.make_key = names.make_key and served.model_key = names.model_key
