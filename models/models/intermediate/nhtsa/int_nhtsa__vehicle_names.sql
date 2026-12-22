-- One spelling per make and per model: the one most rows of both files use, then the first.
with named as (
    select make_key, model_key, served_make, served_model from {{ ref('stg_nhtsa__complaints') }}
    union all
    select make_key, model_key, served_make, served_model from {{ ref('stg_nhtsa__recalls') }}
),

makes as (
    select
        make_key,
        served_make as make,
        row_number() over (partition by make_key order by count(*) desc, served_make) as choice
    from named
    group by make_key, served_make
),

models as (
    select
        make_key,
        model_key,
        served_model as model,
        row_number() over (
            partition by make_key, model_key order by count(*) desc, served_model
        ) as choice
    from named
    group by make_key, model_key, served_model
)

select
    models.make_key,
    models.model_key,
    makes.make,
    models.model
from models
inner join makes on models.make_key = makes.make_key and makes.choice = 1
where models.choice = 1
