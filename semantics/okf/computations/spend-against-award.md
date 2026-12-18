---
type: Attested Computation
title: What share of the City of Chicago's fixed contract awards has been paid?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-metric: spend_against_award
x-ledger-lab-version: 1
x-ledger-lab-owner: payables-clerk
x-ledger-lab-group-by: []
---

Answers [`spend_against_award`](/ledger_lab.ossie.yaml#metric:spend_against_award) as MetricFlow does, over the local build.

# Computation

```sql
select
  cast(sum(case when award_held_to > 0 then paid end) as double)
    / cast(nullif(sum(case when award_held_to > 0 then award_held_to end), 0) as double)
    as spend_against_award
from chicago_contract_reconciliation
```
