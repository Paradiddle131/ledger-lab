-- Results round once, half away from zero, to the cent, including halves that float division
-- misrounds. Expected figures are worked by hand at the published rates.
with postings as (
    select
        cast('2024-04-05' as date) as posted_on,
        'USD' as from_currency,
        'GBP' as to_currency,
        {{ exact_decimal('542.05') }} as amount,
        {{ exact_decimal('428.87') }} as expected
    union all
    select
        cast('2024-04-05' as date), 'USD', 'GBP',
        {{ exact_decimal('-542.05') }}, {{ exact_decimal('-428.87') }}
    union all
    select
        cast('2024-04-05' as date), 'USD', 'GBP',
        {{ exact_decimal('1084100542.05') }}, {{ exact_decimal('857730428.87') }}
    union all
    select
        cast('2024-04-05' as date), 'USD', 'EUR',
        {{ exact_decimal('542.05') }}, {{ exact_decimal('500.00') }}
    union all
    select
        cast('2024-03-25' as date), 'EUR', 'USD',
        {{ exact_decimal('10.00') }}, {{ exact_decimal('10.84') }}
    union all
    select
        cast('2024-03-25' as date), 'EUR', 'USD',
        {{ exact_decimal('-10.00') }}, {{ exact_decimal('-10.84') }}
    union all
    select
        cast('2024-03-25' as date), 'EUR', 'GBP',
        {{ exact_decimal('0.01') }}, {{ exact_decimal('0.01') }}
    union all
    select
        cast('2024-03-25' as date), 'GBP', 'USD',
        {{ exact_decimal('0.00') }}, {{ exact_decimal('0.00') }}
),

translated as (
    {{ translate_currency(
        'postings', 'amount', 'from_currency', 'to_currency', rate_date='posted_on'
    ) }}
)

select
    posted_on,
    from_currency,
    to_currency,
    amount,
    expected,
    translated_amount
from translated
where translated_amount is null or translated_amount != expected
