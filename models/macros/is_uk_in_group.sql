{#- Whether a payment is the Department for Transport paying one of its own landed paying bodies,
    by the supplier names `uk_transport_own_bodies` lists. The group totals leave it out, and the
    tests that rebuild them must too. -#}
{% macro is_uk_in_group(entity_id, vendor_name) %}
    ({{ entity_id }} = 'uk-transport' and upper(trim({{ vendor_name }})) in (
        select own_bodies.supplier from {{ ref('uk_transport_own_bodies') }} as own_bodies
    ))
{%- endmacro %}
