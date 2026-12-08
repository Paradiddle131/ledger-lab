-- Quality flags over the landed GLEIF register: each record as landed, plus the typed values and
-- the counts of records the filter left out, read from the file's metadata.
with countries as (
    select string_agg(country || ' ' || records, ', ' order by country) as records_of_countries
    from (
        select "Entity_LegalAddress_Country" as country, count(*) as records
        from landed
        group by 1
    )
),
left_out as (
    select
        sum(value::integer) filter (where key = 'sole proprietor category') as sole_proprietors,
        sum(value::integer) filter (where key = 'unknown or blank category') as unknown_category,
        sum(value::integer) filter (where key like 'sole proprietorship %') as sole_proprietorships,
        sum(value::integer) filter (where key like 'partnership %') as partnerships,
        sum(value::integer) filter (where key = 'partnership 62Y3') as dutch_firms,
        sum(value::integer) filter (where key like 'no legal form, %') as without_legal_form,
        sum(value::integer) filter (where key = 'other names blanked') as other_names_blanked
    from json_each((select value from landed_metadata where key = 'left out'))
)
select
    landed.*,
    cast(
        strftime(try_cast(left("Registration_LastUpdateDate", 10) as date), '%Y%m%d')
        as integer
    ) as updated_on,
    countries.records_of_countries,
    cast("Entity_LegalForm_EntityLegalFormCode" in ('8888', '9999') as integer)
        as is_without_real_legal_form,
    left_out.sole_proprietors as left_out_sole_proprietors,
    left_out.unknown_category as left_out_unknown_category,
    left_out.sole_proprietorships as left_out_sole_proprietorships,
    left_out.partnerships as left_out_partnerships,
    left_out.dutch_firms as left_out_dutch_firms,
    left_out.without_legal_form as left_out_without_legal_form,
    left_out.other_names_blanked as other_names_blanked
from landed
cross join left_out
cross join countries
