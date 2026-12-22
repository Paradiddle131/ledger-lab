-- One row per recall, with the complaints NHTSA had already received about the same make, model,
-- model year and part group on any earlier day; null for a recall as old as the first complaint.
with recalls as (
    select distinct
        recall_id,
        received_on,
        manufacturer,
        units_affected,
        do_not_drive,
        defect,
        consequence,
        remedy
    from {{ ref('stg_nhtsa__recalls') }}
),

earlier as (
    select
        recalls.recall_id,
        count(distinct complaints.complaint_id) as complaints_before
    from recalls
    inner join {{ ref('recalled_vehicles') }} as vehicles
        on recalls.recall_id = vehicles.recall_id
    inner join {{ ref('vehicle_complaints') }} as complaints
        on
            vehicles.make = complaints.make
            and vehicles.model = complaints.model
            and vehicles.model_year = complaints.model_year
            and complaints.received_on < recalls.received_on
    inner join {{ ref('complaint_parts') }} as parts
        on
            complaints.complaint_id = parts.complaint_id
            and vehicles.part_group = parts.part_group
    group by recalls.recall_id
)

select
    recalls.recall_id,
    recalls.received_on,
    recalls.manufacturer,
    recalls.units_affected,
    recalls.do_not_drive,
    recalls.defect,
    recalls.consequence,
    recalls.remedy,
    case
        when recalls.received_on > complaints.begin_on then coalesce(earlier.complaints_before, 0)
    end as complaints_before
from recalls
cross join (
    select min(received_on) as begin_on from {{ ref('vehicle_complaints') }}
) as complaints
left join earlier on recalls.recall_id = earlier.recall_id
