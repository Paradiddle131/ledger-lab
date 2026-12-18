---
type: Attested Computation
title: What share of the fixed awards of the contracts Chicago first approved in each year has been paid?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-metric: spend_against_award
x-ledger-lab-version: 1
x-ledger-lab-owner: payables-clerk
x-ledger-lab-group-by:
- metric_time__year
---

Answers [`spend_against_award`](/ledger_lab.ossie.yaml#metric:spend_against_award) as MetricFlow does, over the local build.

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
