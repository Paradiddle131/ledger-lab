{# The texts together pass a persona's cap on one query's bytes, so a query reads them by month. #}
{% set by_month = {'field': 'received_on', 'data_type': 'date', 'granularity': 'month'} %}
{{ config(partition_by=by_month if target.type == 'bigquery' else none) }}
-- One row per complaint about a vehicle; every served row of a complaint repeats these columns.
select distinct
    served.complaint_id,
    served.received_on,
    served.incident_on,
    names.make,
    names.model,
    served.model_year,
    served.crash,
    served.fire,
    served.injuries,
    served.deaths,
    served.narrative
from {{ ref('stg_nhtsa__complaints') }} as served
inner join {{ ref('int_nhtsa__vehicle_names') }} as names
    on served.make_key = names.make_key and served.model_key = names.model_key
