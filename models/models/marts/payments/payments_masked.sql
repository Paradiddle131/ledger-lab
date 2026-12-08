-- Payments as masked readers see them; tagged columns follow access/columns.yaml.
{%- set masked = {
    'vendor_name': 'hash',
    'document_number': 'hash',
    'vendor_person_key': 'hash',
} %}
{%- set columns = [
    'payment_key',
    'entity_id',
    'currency',
    'payment_date',
    'fiscal_year',
    'fiscal_period',
    'amount',
    'vendor_name',
    'vendor_is_hashed',
    'document_number',
    'contract_number',
    'award_after_revisions',
    'source_table',
    'is_repeat',
    'vendor_organisation_name',
    'vendor_person_key',
    'document_reference',
] %}

select
    {% for column in columns -%}
    {%- if column in masked %}{{ mask(column, masked[column]) }} as {{ column }}
    {%- else %}{{ column }}{% endif %}{{ ',' if not loop.last }}
    {% endfor %}
from {{ ref('payments') }}
