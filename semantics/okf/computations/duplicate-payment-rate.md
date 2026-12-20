---
type: Attested Computation
title: Counting every row, dated or not, what share of the City of Chicago's served payment rows repeat another served row?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-group-by: []
extra:
  resource:
    labels:
      metric: duplicate_payment_rate
      version: "1"
      owner: payables-clerk
---

Answers [`duplicate_payment_rate`](/metrics/duplicate-payment-rate.md) as MetricFlow does, over the local build.

# Computation

```sql
select
  cast(sum(case when is_repeat then 1 else 0 end) as double)
    / cast(nullif(count(*), 0) as double) as duplicate_payment_rate
from payments
where entity_id = 'chicago'
```
