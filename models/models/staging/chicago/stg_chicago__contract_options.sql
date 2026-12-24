-- What `ingest/chicago/options.py` read of each contract's original, null where it read none.
{#- That reader is run by hand, so a local landing without its file builds with no row. #}
{% set file = env_var('LEDGER_LAB_LANDING', 'landing') ~ '/contract-options' -%}
{% set absent = execute and var('source_rows') == 'landed' and target.type == 'duckdb'
    and not run_query("select file from glob('" ~ file ~ "')").rows -%}
select
{%- if absent %}
    cast(null as varchar) as contract_number,
    cast(null as integer) as option_months,
    cast(null as integer) as bridge_days,
    cast(null as integer) as page,
    cast(null as boolean) as until_new_award,
    cast(null as boolean) as until_orders_finish,
    cast(null as boolean) as contradicts_itself,
    cast(null as varchar) as pdf_sha256
limit 0
{%- else %}
    contract_number,
    option_months,
    bridge_days,
    page,
    until_new_award,
    until_orders_finish,
    contradicts_itself,
    pdf_sha256
from {{ landed_or_sample('landing', 'contract-options', 'contract_options_sample') }}
{%- endif %}
