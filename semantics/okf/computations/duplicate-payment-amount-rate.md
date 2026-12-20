---
type: Attested Computation
title: What share of the dollars of the City of Chicago's served payment rows sits on rows that repeat another served row?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-group-by: []
extra:
  resource:
    labels:
      metric: duplicate_payment_amount_rate
      version: "1"
      owner: payables-clerk
---

Answers [`duplicate_payment_amount_rate`](/metrics/duplicate-payment-amount-rate.md) as MetricFlow does, over the local build.

# Computation

```sql
select
  cast(sum(case when is_repeat then amount else 0 end) as double)
    / cast(nullif(sum(amount), 0) as double) as duplicate_payment_amount_rate
from payments
where entity_id = 'chicago'
```
