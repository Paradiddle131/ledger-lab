---
type: Attested Computation
title: What share of the dollars of the City of Chicago's served payment rows sits on rows that repeat another served row?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-metric: duplicate_payment_amount_rate
x-ledger-lab-version: 1
x-ledger-lab-owner: payables-clerk
x-ledger-lab-group-by: []
---

Answers [`duplicate_payment_amount_rate`](/ledger_lab.ossie.yaml#metric:duplicate_payment_amount_rate) as MetricFlow does, over the local build.

# Computation

```sql
select
  cast(sum(case when is_repeat then amount else 0 end) as double)
    / cast(nullif(sum(amount), 0) as double) as duplicate_payment_amount_rate
from payments
where entity_id = 'chicago'
```
