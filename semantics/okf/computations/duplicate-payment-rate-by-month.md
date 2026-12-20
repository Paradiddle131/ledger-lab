---
type: Attested Computation
title: By month of payment date, what share of the City of Chicago's served payment rows repeat another served row?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-group-by:
- metric_time__month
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
  date_trunc('month', payment_date) as metric_time__month,
  cast(sum(case when is_repeat then 1 else 0 end) as double)
    / cast(nullif(count(*), 0) as double) as duplicate_payment_rate
from payments
where entity_id = 'chicago'
group by date_trunc('month', payment_date)
```
