-- A file's rows lie in one calendar month, the key a later file supersedes.
select source_file, count(distinct file_month) as months
from {{ ref('int_uk_transport__payment_versions') }}
group by source_file
having count(distinct file_month) <> 1
