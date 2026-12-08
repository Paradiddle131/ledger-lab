{#- On BigQuery a node with a `schema` config lands in that dataset, trimmed; every other node,
    and every node on another target, lands in the profile's schema. -#}
{% macro generate_schema_name(custom_schema_name, node) -%}
{%- if custom_schema_name is none or target.type != 'bigquery' -%}
{{ target.schema }}
{%- else -%}
{{ custom_schema_name | trim }}
{%- endif -%}
{%- endmacro %}
