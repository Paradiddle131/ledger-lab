-- A check date is a day or a bare year; only a bare-year row may lack a voucher.
select payment_key, payment_date, rolled_up_year, voucher_number
from {{ ref('stg_chicago__payments') }}
where
    (payment_date is null) = (rolled_up_year is null)
    or (rolled_up_year is null) <> (voucher_number is not null)
