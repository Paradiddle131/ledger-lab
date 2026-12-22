---
type: Attested Computation
title: What share of the fixed awards of the contracts Chicago first approved in each year has been paid?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-group-by:
- metric_time__year
extra:
  resource:
    labels:
      metric: spend_against_award
      version: "2"
      owner: payables-clerk
---

Answers [`spend_against_award`](/metrics/spend-against-award.md) as MetricFlow does, over the local build.

# Computation

```sql
select
  date_trunc('year', first_approved_on) as metric_time__year,
  cast(sum(case when award_held_to > 0 then paid end) as double)
    / cast(nullif(sum(case when award_held_to > 0 then award_held_to end), 0) as double)
    as spend_against_award
from chicago_contract_reconciliation
group by date_trunc('year', first_approved_on)
```
