{#- A make or model with its spacing and punctuation dropped, so `C 300` and `C300` are one car. A
    plus stays: it marks another version. -#}
{% macro vehicle_name_key(name) -%}
    translate(upper({{ name }}), ' -./,_()', '')
{%- endmacro %}

{#- The served make and model, and the key each is matched on. NHTSA prefixes a retired catalogue
    name `redundant`, and files one pickup as DODGE `RAM 1500` and as RAM `1500`. -#}
{% macro vehicle_names(make, model) -%}
    {%- set name = "trim(replace(replace(" ~ model ~ ", 'redundant ', ''), 'REDUNDANT ', ''))" -%}
    {%- set pickup = "trim(" ~ make ~ ") = 'DODGE' and " ~ name ~ " like 'RAM %00'" -%}
    {%- set maker = "case when " ~ pickup ~ " then 'RAM' else trim(" ~ make ~ ") end" -%}
    {%- set car = "case when " ~ pickup ~ " then substr(" ~ name ~ ", 5) else " ~ name ~ " end" -%}
    {{ maker }} as served_make,
    {{ car }} as served_model,
    {{ vehicle_name_key(maker) }} as make_key,
    {{ vehicle_name_key(car) }} as model_key
{%- endmacro %}

{#- A `YYYYMMDD` text as a date. -#}
{% macro compact_date(day) -%}
    cast({{ dbt.concat(['substr(' ~ day ~ ', 1, 4)', "'-'", 'substr(' ~ day ~ ', 5, 2)', "'-'",
        'substr(' ~ day ~ ', 7, 2)']) }} as date)
{%- endmacro %}

{#- The component's first level, under the one name both files' parts share. -#}
{% macro part_group(component) -%}
    coalesce(renamed.part_group, trim({{ dbt.split_part(component, "':'", 1) }}))
{%- endmacro %}
