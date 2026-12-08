-- Two files for one month published together would both be current and count twice.
select file_month, published_at, count(distinct source_file) as files
from {{ ref('int_uk_transport__payment_versions') }}
group by file_month, published_at
having count(distinct source_file) > 1
