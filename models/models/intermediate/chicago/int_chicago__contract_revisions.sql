-- One row per contract and revision, with the amount it adds or takes off. Revisions carrying
-- legacy document numbers (`C514026`-style) count as revisions too.
-- A revision served on several rows counts once; its rows must agree on amount and approval day.
select
    contract_number,
    revision_number,
    award_amount,
    approved_on,
    count(*) as served_rows
from {{ ref('stg_chicago__contracts') }}
group by contract_number, revision_number, award_amount, approved_on
