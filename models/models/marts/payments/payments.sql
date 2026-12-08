-- The payments data product: one row per payment of every entity, in one column shape.
-- An entity joins by adding its model to `entities`.
{%- set entities = [
    'int_chicago__payments',
    'int_uk_transport__payments',
] %}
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
] %}

with shared as (
    {% for entity in entities %}
        select {{ columns | join(', ') }} from {{ ref(entity) }}
        {% if not loop.last %}union all{% endif %}
    {% endfor %}
),

-- Voucher numbers a hashed Chicago payee carries; no clear reference may show them.
beside_a_hashed_payee as (
    select distinct document_number
    from shared
    where entity_id = 'chicago' and vendor_is_hashed and document_number is not null
)

select
    {% for column in columns %}shared.{{ column }},
    {% endfor -%}
    case when not shared.vendor_is_hashed then shared.vendor_name end as vendor_organisation_name,
    case when shared.vendor_is_hashed then shared.vendor_name end as vendor_person_key,
    -- Chicago only: the UK landing already hashes its numbers. `Multiple` names no document.
    case
        when
            shared.entity_id = 'chicago'
            and not shared.vendor_is_hashed
            and shared.document_number <> 'Multiple'
            and beside_a_hashed_payee.document_number is null
            then shared.document_number
    end as document_reference
from shared
left join beside_a_hashed_payee
    on shared.document_number = beside_a_hashed_payee.document_number
